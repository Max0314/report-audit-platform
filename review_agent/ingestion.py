import base64
from decimal import Decimal
import json
import re

import pymupdf

from .contracts import fingerprint
from .engine import PDF_LOCK, InputFile, ReviewError, expand_inputs, normalized, sha256


def load_inputs(request, supplied, policy):
    inputs = list(supplied or [])
    unresolved = []
    for attachment in request.get("attachments", []):
        if not isinstance(attachment, dict) or not isinstance(attachment.get("name"), str) or not attachment["name"]:
            raise ValueError("附件缺少有效name")
        content = attachment.get("content_base64")
        if content is None:
            unresolved.append(attachment["name"])
            continue
        if not isinstance(content, str) or len(content) > policy["maximum_input_bytes"] * 4 // 3 + 8:
            raise ReviewError("附件编码大小超过上限")
        try:
            binary = base64.b64decode(content, validate=True)
        except (ValueError, TypeError) as error:
            raise ReviewError("附件不是有效base64编码") from error
        if attachment.get("sha256") and attachment["sha256"] != sha256(binary):
            raise ReviewError("附件原件哈希与连接器声明不符")
        inputs.append(InputFile(attachment["name"], binary))
    if sum(len(item.content) for item in inputs) > policy["maximum_input_bytes"]:
        raise ReviewError("附件原件总大小超过上限")
    return inputs, unresolved


def pdf_documents(inputs, policy):
    if not inputs:
        return []
    expanded, skipped = expand_inputs(inputs, policy)
    documents = []
    total_pages = 0
    with PDF_LOCK:
        for index, source in enumerate(expanded, start=1):
            entry = {
                "id": f"D{index:03d}", "name": source.name, "sha256": sha256(source.content),
                "pages": [], "page_count": 0, "provenance": "original_pdf",
                "original_hash_verified_by_agent": True,
            }
            try:
                with pymupdf.open(stream=source.content, filetype="pdf") as document:
                    if document.needs_pass:
                        raise ReviewError("PDF加密")
                    entry["page_count"] = len(document)
                    total_pages += len(document)
                    if total_pages > policy["maximum_pages"]:
                        raise ReviewError("PDF总页数超过上限")
                    for page_number, page in enumerate(document, start=1):
                        text = page.get_text("text", sort=True)
                        entry["pages"].append({
                            "page": page_number, "text": text[:30000], "truncated": len(text) > 30000,
                            "needs_visual_review": len(normalized(text)) < policy["minimum_text_characters"],
                        })
            except (RuntimeError, ValueError, ReviewError) as error:
                if "超过上限" in str(error):
                    raise
                entry["parse_error"] = "原件加密或无法解析，需人工核验"
            documents.append(entry)
    return documents


def parsed_documents(request, starting_index, policy):
    documents = []
    total_pages = 0
    total_characters = 0
    for index, source in enumerate(request.get("documents", []), start=starting_index):
        if (
            not isinstance(source, dict) or not isinstance(source.get("name"), str)
            or not 1 <= len(source["name"]) <= 300 or not isinstance(source.get("pages"), list)
        ):
            raise ValueError("解析文档缺少名称或pages数组")
        pages = []
        for page in source["pages"]:
            if (
                not isinstance(page, dict) or type(page.get("page")) is not int or page["page"] <= 0
                or not isinstance(page.get("text"), str) or len(page["text"]) > 30000
            ):
                raise ValueError("解析页缺少有效页码或文字（每页最多30000字符）")
            total_characters += len(page["text"])
            pages.append({
                "page": page["page"], "text": page["text"], "truncated": page.get("truncated") is True,
                "needs_visual_review": page.get("text_source") not in {"embedded_pdf_text", "verified_ocr"}
                or len(normalized(page["text"])) < policy["minimum_text_characters"],
            })
        if not pages or len({page["page"] for page in pages}) != len(pages):
            raise ValueError("解析文档没有页或页码重复")
        page_count = source.get("page_count", max(page["page"] for page in pages))
        if type(page_count) is not int or not 1 <= page_count <= policy["maximum_pages"] or page_count < max(page["page"] for page in pages):
            raise ValueError("解析文档page_count不正确")
        total_pages += page_count
        if total_pages > policy["maximum_pages"] or total_characters > 20 * 1024 ** 2:
            raise ReviewError("解析文档总页数或文字超过上限")
        original_hash = source.get("sha256", "")
        if not isinstance(original_hash, str) or original_hash and not re.fullmatch(r"[0-9a-f]{64}", original_hash):
            raise ValueError("解析文档sha256格式不正确")
        documents.append({
            "id": f"D{index:03d}", "name": source["name"],
            "sha256": original_hash or fingerprint(pages), "original_hash_verified_by_agent": False,
            "original_hash_supplied": bool(original_hash), "pages": pages, "page_count": page_count,
            "provenance": "connector_extracted_text", "pages_missing": len(pages) != page_count,
        })
    return documents


def parsed_rules(documents, policy, expected_model):
    findings = []

    def add(code, source, page_number, title, evidence, recommendation):
        findings.append({
            "code": code, "status": "待人工核对", "title": title,
            "file": source["name"], "pages": [page_number], "evidence": evidence,
            "recommendation": recommendation, "origin": "connector_text_rules",
        })

    for document in documents:
        report_ids = {}
        for page in document["pages"]:
            text = page["text"]
            pattern = (
                r"(公司名称|委托单位|生产单位|送检单位|送样单位)\s*[:：]?\s*"
                r"([\u4e00-\u9fff \t]{2,55}?(?:有限责任公司|有限公司))"
            )
            for match in re.finditer(pattern, text):
                company = normalized(match[2])
                if company == policy["company"]["chinese"]:
                    continue
                if match[1] == "公司名称" and company in policy["laboratories"]:
                    continue
                code = "COMPANY_CONFIRM" if company in policy["confirmation_names"] else "COMPANY_MISMATCH"
                add(code, document, page["page"], "公司主体与默认值不同", match.group(0),
                    "请测试人员核对实际主体和字段角色；网络科技不默认通过，不擅自替换。")
            numeric = (
                r"要求\s*[:：]\s*([A-Za-z][A-Za-z0-9_]*)\s*(≤|≥)\s*(-?\d+(?:\.\d+)?)\s*(ms|mV|V|s)"
                r"\s*实测\s*[:：]\s*\1\s*[=＝]\s*(-?\d+(?:\.\d+)?)\s*\4\s*(Pass|合格)"
            )
            for match in re.finditer(numeric, text, re.I):
                limit, measured = Decimal(match[3]), Decimal(match[5])
                if not (measured <= limit if match[2] == "≤" else measured >= limit):
                    add("NUMERIC_VERDICT", document, page["page"], "实测超限却判合格", match.group(0),
                        "核对有效规格、单位和原始记录，必要时补正或复测。")
            for identifier in re.findall(r"报告编号\s*[:：]\s*(BG-[A-Z]{1,5}\d{6,12})", text):
                report_ids.setdefault(identifier, []).append(page["page"])
            if expected_model:
                for match in re.finditer(r"(?:产品型号|样品型号)\s*[:：]?\s*([A-Za-z][A-Za-z0-9_-]+)", text):
                    if normalized(match[1]).lower() != normalized(expected_model).lower():
                        add("MODEL_MISMATCH", document, page["page"], "产品型号与表单不一致",
                            match.group(0), "核对是否引用其他产品或型号误填。")
        if len(report_ids) > 1:
            add("REPORT_ID_CONFLICT", document, min(number for numbers in report_ids.values() for number in numbers),
                "报告编号不统一", json.dumps(report_ids, ensure_ascii=False), "请出具机构核对登记台账。")
    return findings
