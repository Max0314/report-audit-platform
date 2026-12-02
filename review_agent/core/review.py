from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
import hashlib
import io
from pathlib import PurePosixPath
import re
import unicodedata
import zipfile

import pymupdf

from . import ENGINE_VERSION


class ReviewError(Exception):
    pass


@dataclass
class InputFile:
    name: str
    content: bytes = field(repr=False)


def normalized(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value)))


def sha256(content):
    return hashlib.sha256(content).hexdigest()


def safe_name(name):
    selected = unicodedata.normalize("NFKC", name.replace("\\", "/"))
    path = PurePosixPath(selected)
    if (
        not selected or path.is_absolute() or ".." in path.parts
        or ":" in selected or any(ord(character) < 32 for character in selected)
    ):
        raise ReviewError("附件或压缩包文件名不安全")
    return selected


def expand_inputs(inputs, policy):
    documents = []
    skipped = []
    compressed_bytes = sum(len(item.content) for item in inputs)
    if compressed_bytes > policy["maximum_input_bytes"]:
        raise ReviewError("附件总大小超过配置上限")
    total_bytes = 0
    file_count = 0
    for source in inputs:
        source_name = safe_name(source.name)
        suffix = PurePosixPath(source_name).suffix.lower()
        if suffix == ".pdf":
            total_bytes += len(source.content)
            documents.append(InputFile(source_name, source.content))
            file_count += 1
        elif suffix == ".zip":
            try:
                with zipfile.ZipFile(io.BytesIO(source.content)) as package:
                    entries = [entry for entry in package.infolist() if not entry.is_dir()]
                    file_count += len(entries)
                    if file_count > policy["maximum_files"]:
                        raise ReviewError("压缩包文件数超过配置上限")
                    for entry in entries:
                        name = entry.filename
                        if not entry.flag_bits & 0x800:
                            try:
                                name = name.encode("cp437").decode("gbk")
                            except (UnicodeError, LookupError):
                                name = entry.filename
                        name = safe_name(name)
                        if entry.flag_bits & 1:
                            raise ReviewError("不支持加密压缩包")
                        if entry.external_attr >> 16 & 0o170000 == 0o120000:
                            raise ReviewError("不支持压缩包符号链接")
                        total_bytes += entry.file_size
                        if total_bytes > policy["maximum_uncompressed_bytes"]:
                            raise ReviewError("解压后总大小超过配置上限")
                        if entry.file_size / max(entry.compress_size, 1) > policy["maximum_compression_ratio"]:
                            raise ReviewError("压缩比超过配置上限")
                        full_name = f"{source_name}/{name}"
                        if PurePosixPath(name).suffix.lower() != ".pdf":
                            skipped.append(full_name)
                            continue
                        documents.append(InputFile(full_name, package.read(entry)))
            except (zipfile.BadZipFile, RuntimeError, OSError, NotImplementedError) as error:
                raise ReviewError("压缩包损坏、加密或压缩格式不受支持") from error
        else:
            skipped.append(source_name)
            file_count += 1
        if file_count > policy["maximum_files"] or total_bytes > policy["maximum_uncompressed_bytes"]:
            raise ReviewError("附件文件数或解压大小超过配置上限")
    if not documents:
        raise ReviewError("未找到可审核PDF；仅支持PDF和单层ZIP中的PDF")
    names = [document.name for document in documents]
    if len(names) != len(set(names)):
        raise ReviewError("压缩包存在重复文件名，无法可靠定位")
    return documents, skipped


FIELD_LABELS = (
    "公司名称", "委托单位", "生产单位", "送检单位", "送样单位", "付款单位",
    "委托地址", "生产日期", "收样日期", "产品型号", "样品型号", "样品名称",
    "样品数量", "样品总数", "检测地点", "抽样地点", "母样数量", "样品状态",
    "硬件版本", "软件版本", "软件内控版本", "送检日期", "送检线体", "批次号",
    "型号", "序列号", "项目编号", "报告编号", "测试编号", "检测项目", "原始记录编号",
    "CORP.NAME", "ADD", "TEL", "地址",
    "产品名称", "检测类型", "取样方式", "检测目的", "签发日期", "样品商标",
    "到样日期", "检测日期", "检测环境", "联系电话", "联系地址", "邮政编码", "电子邮件",
    "样品编号", "端口信息", "天线", "SN或MAC",
)
PRIMARY_FIELDS = {"公司名称", "委托单位", "生产单位", "送检单位", "送样单位", "付款单位"}
LABEL_PATTERN = "|".join(
    r"[ \t]*".join(re.escape(character) for character in label)
    if re.search(r"[\u4e00-\u9fff]", label) else re.escape(label)
    for label in sorted(FIELD_LABELS, key=len, reverse=True)
)
FIELD_PATTERN = re.compile(
    rf"(?m)^[ \t]*(?P<label>{LABEL_PATTERN})[ \t]*[:：]?[ \t]*(?P<rest>[^\n]*)", re.IGNORECASE
)


def extract_page_fields(page):
    lines = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            text = "".join(span["text"] for span in line["spans"]).strip()
            if text:
                lines.append({"text": text, "bbox": line["bbox"]})
    anchors = []
    for index, line in enumerate(lines):
        match = FIELD_PATTERN.match(line["text"])
        if match:
            anchors.append({
                "index": index, "label": normalized(match["label"]),
                "value": match["rest"].strip(), "bbox": line["bbox"],
            })
    fields = []
    for anchor in anchors:
        if anchor["value"]:
            fields.append((anchor["label"], anchor["value"]))
            continue
        left, top, right, bottom = anchor["bbox"]
        center = (top + bottom) / 2
        column_anchors = [
            other for other in anchors
            if other is not anchor and abs(other["bbox"][0] - left) < 15
            and re.search(r"[\u4e00-\u9fff]", other["label"])
        ]
        above = [(other["bbox"][1] + other["bbox"][3]) / 2 for other in column_anchors if other["bbox"][3] < top]
        below = [(other["bbox"][1] + other["bbox"][3]) / 2 for other in column_anchors if other["bbox"][1] > bottom]
        row_top = max(center - 55, (max(above) + center) / 2 if above else center - 24)
        row_bottom = min(center + 55, (min(below) + center) / 2 if below else center + 24)
        next_columns = [
            other["bbox"][0] for other in anchors
            if other["bbox"][0] > right + 3
            and row_top < (other["bbox"][1] + other["bbox"][3]) / 2 < row_bottom
        ]
        row_right = min(next_columns) if next_columns else page.rect.width
        candidates = [
            line for index, line in enumerate(lines)
            if index != anchor["index"] and line["bbox"][0] >= right - 1
            and line["bbox"][0] < row_right
            and row_top < (line["bbox"][1] + line["bbox"][3]) / 2 < row_bottom
            and not FIELD_PATTERN.match(line["text"])
        ]
        candidates.sort(key=lambda line: (round(line["bbox"][1] / 3), line["bbox"][0]))
        if candidates:
            fields.append((anchor["label"], "\n".join(line["text"] for line in candidates)[:180]))
    return fields


def compare_measurement(operator, criterion, measured):
    return {
        "≤": measured <= criterion, "<=": measured <= criterion,
        "≥": measured >= criterion, ">=": measured >= criterion,
        "<": measured < criterion, ">": measured > criterion,
        "±": abs(measured) <= abs(criterion),
    }[operator]


def review_files(inputs, policy, expected_model=""):
    documents, skipped = expand_inputs(inputs, policy)
    findings = {}
    inventory = []
    versions = {"硬件版本": {}, "软件版本": {}}
    total_pages = 0
    scan_pages = []
    checked_measurements = 0

    def add(code, severity, status, title, name, page, evidence, recommendation, observed=""):
        key = (code, name, observed or evidence)
        if key in findings:
            if page and page not in findings[key]["pages"]:
                findings[key]["pages"].append(page)
            return
        findings[key] = {
            "code": code, "severity": severity, "status": status, "title": title,
            "file": name, "pages": [page] if page else [], "evidence": evidence,
            "recommendation": recommendation,
        }

    for document_input in documents:
        name = document_input.name
        report_ids = {}
        texts = []
        try:
            with pymupdf.open(stream=document_input.content, filetype="pdf") as document:
                if document.needs_pass:
                    raise ReviewError("PDF加密")
                total_pages += len(document)
                if total_pages > policy["maximum_pages"]:
                    raise ReviewError("PDF总页数超过配置上限")
                if not len(document):
                    raise ReviewError("PDF没有页面")
                inventory.append({"file": name, "pages": len(document), "sha256": sha256(document_input.content)})
                for page_number, page in enumerate(document, start=1):
                    text = unicodedata.normalize("NFKC", page.get_text("text"))
                    sorted_text = unicodedata.normalize("NFKC", page.get_text("text", sort=True))
                    texts.append(text)
                    if len(normalized(text)) < policy["minimum_text_characters"]:
                        scan_pages.append({"file": name, "page": page_number})
                    fields = extract_page_fields(page)
                    laboratory_footer = any(
                        label == "公司名称" and normalized(raw_value) in policy["laboratories"]
                        for label, raw_value in fields
                    )
                    for label, raw_value in fields:
                        value = normalized(raw_value)
                        if label in PRIMARY_FIELDS:
                            candidate = re.search(r"([\u4e00-\u9fff]{2,45}?(?:有限责任公司|有限公司|公司))", value)
                            company = candidate.group(1) if candidate else ""
                            if value.startswith("长虹新网科技") and not company:
                                company = "长虹新网科技"
                            if not company or label == "公司名称" and company in policy["laboratories"]:
                                continue
                            if company in policy["confirmation_names"]:
                                add(
                                    "COMPANY_CONFIRM", "中", "待测试人员核对",
                                    "出现网络科技名称，需核对本次主体", name, page_number,
                                    f"{label}：{company}；默认：{policy['company']['chinese']}。",
                                    "请测试人员核对实际主体并在审批留存依据；不自动替换或直接通过。",
                                    company,
                                )
                            elif company != policy["company"]["chinese"]:
                                add(
                                    "COMPANY_MISMATCH", "高", "待测试人员核对",
                                    "主公司名称与默认全称不一致", name, page_number,
                                    f"{label}：{company}；默认：{policy['company']['chinese']}。",
                                    "请测试人员确认后由报告出具单位补正，不修改已签章原件。",
                                    company,
                                )
                        footer_keys = {
                            "CORP.NAME": "english", "ADD": "address_english", "TEL": "telephone",
                        }
                        if label.upper() in footer_keys and not laboratory_footer:
                            footer_key = footer_keys[label.upper()]
                            first_line = raw_value.splitlines()[0].strip()
                            first_line = re.split(r"\s+(?=公司名称|地址|TEL|ADD)", first_line)[0]
                            if normalized(first_line).upper() != normalized(policy["company"][footer_key]).upper():
                                add(
                                    "COMPANY_FOOTER", "中", "待测试人员核对",
                                    "公司英文页脚字段与默认值不同", name, page_number,
                                    f"{label}：{first_line}；默认：{policy['company'][footer_key]}。",
                                    "确认该字段属于主公司而非检测机构后核对补正。",
                                    label,
                                )
                        if label == "地址" and not laboratory_footer and any(field_label == "公司名称" for field_label, value_text in fields):
                            first_line = raw_value.splitlines()[0].strip()
                            if normalized(first_line) != normalized(policy["company"]["address_chinese"]):
                                add(
                                    "COMPANY_ADDRESS", "中", "待测试人员核对",
                                    "公司中文地址与默认值不同", name, page_number,
                                    first_line, "请测试人员核对公司地址和报告页脚。",
                                )
                        if label in {"型号", "产品型号", "样品型号"} and expected_model:
                            model_text = re.sub(r"([_-])\s+", r"\1", raw_value)
                            models = re.findall(r"[A-Za-z][A-Za-z0-9]*[-_][A-Za-z0-9_-]+", model_text)
                            for model in models:
                                if model.lower() != normalized(expected_model).lower():
                                    add(
                                        "MODEL_MISMATCH", "高", "待测试人员核对",
                                        "产品型号与审批指定型号不同", name, page_number,
                                        f"报告：{model}；审批基准：{expected_model}。",
                                        "核对是否附错产品报告或型号字段误填。", model,
                                    )
                        if label in versions:
                            version_match = re.search(r"(?:HWVer-[A-Za-z0-9_-]+|V\d+[A-Za-z0-9._-]*)", raw_value, re.I)
                            if version_match:
                                version = version_match.group(0)
                                versions[label].setdefault(version, []).append({"file": name, "page": page_number})
                    for report_id in re.findall(r"报告编号\s*[:：]\s*(BG-[A-Z]{1,5}\d{6,12})", text):
                        report_ids.setdefault(report_id, []).append(page_number)
                    for term in policy["suspicious_template_terms"]:
                        if term in text:
                            add(
                                "TEMPLATE_TERM", "中", "待测试人员核对",
                                "发现需核对的模板/供应商词语", name, page_number,
                                f"出现“{term}”。", "核对是否属于本项目；不据此认定另一家公司生产。", term,
                            )
                    for block in page.get_text("blocks"):
                        block_text = unicodedata.normalize("NFKC", block[4])
                        pattern = (
                            r"要求\s*[:：]\s*(?P<variable>[A-Za-z][A-Za-z0-9_]*)\s*"
                            r"(?P<operator>≤|≥|<=|>=|<|>)\s*(?P<limit>-?\d+(?:\.\d+)?)\s*"
                            r"(?P<unit>ms|us|μs|µs|ns|s|mV|V)\b"
                            r"\s*实测\s*[:：]\s*(?P=variable)\s*[=＝]\s*"
                            r"(?P<measured>-?\d+(?:\.\d+)?)\s*(?P=unit)\b"
                            r"\s*(?P<result>Pass|合格|Fail|不合格)"
                        )
                        for match in re.finditer(pattern, block_text, re.I):
                            checked_measurements += 1
                            valid = compare_measurement(
                                match["operator"], Decimal(match["limit"]), Decimal(match["measured"]),
                            )
                            passed = match["result"].lower() in {"pass", "合格"}
                            if valid != passed:
                                add(
                                    "NUMERIC_VERDICT", "严重", "已确认文档矛盾",
                                    "实测值与阈值判定冲突", name, page_number,
                                    re.sub(r"\s+", " ", match.group(0)),
                                    "核对要求、单位和原始数据；按有效规格补正或复测。",
                                )
                    for line in sorted_text.splitlines():
                        match = re.search(
                            r"\b(dBm|dB|ppm|Mbps)\s+(≥|≤|±)\s*(-?\d+(?:\.\d+)?)"
                            r"\s+(-?\d+(?:\.\d+)?)(?:\s+(-?\d+(?:\.\d+)?))?\s+(合格|不合格|Pass|Fail)\s*$",
                            line,
                        )
                        if match:
                            unit, operator, threshold, first, second, result = match.groups()
                            measured_values = [Decimal(first)] + ([Decimal(second)] if second else [])
                            checked_measurements += len(measured_values)
                            valid = all(compare_measurement(operator, Decimal(threshold), measured) for measured in measured_values)
                            if valid != (result.lower() in {"合格", "pass"}):
                                add(
                                    "NUMERIC_VERDICT", "严重", "已确认文档矛盾",
                                    "表格数值与合格判定冲突", name, page_number,
                                    re.sub(r"\s+", " ", line).strip(),
                                    "核对表格列、单位、阈值和原始测试记录。",
                                )
                    if re.search(r"6\.1[_\s-]*Regression Test Record", text, re.I):
                        stripped = re.sub(r"6\.1[_\s-]*Regression Test Record|回归测试记录|Page\s*\d+\s*[，,]\s*Total\s*\d+\s*page", "", text, flags=re.I)
                        if len(normalized(stripped)) < 30:
                            add(
                                "REGRESSION_EMPTY", "高", "待测试人员核对",
                                "回归测试记录页未填写", name, page_number,
                                "该页只有回归记录标题/页脚。",
                                "核对是否需要回归；如已回归，补日期、方案版本、样机和报告编号。",
                            )
                if len(report_ids) > 1:
                    evidence = "；".join(f"{identifier}：PDF第{','.join(map(str, pages))}页" for identifier, pages in report_ids.items())
                    add(
                        "REPORT_ID_CONFLICT", "高", "已确认文档矛盾",
                        "同一报告出现多个报告编号", name, min(page for pages in report_ids.values() for page in pages),
                        evidence, "请检测机构依据登记台账核对并统一报告编号。",
                    )
                full_text = "\n".join(texts)
                fail_pages = [
                    number for number, text in enumerate(texts, start=1)
                    if re.search(r"\bFail\b|[:：]\s*不合格", text, re.I)
                ]
                has_overall_pass = bool(re.search(r"Overall\s*Result[\s\S]{0,100}\bPass\b", full_text, re.I))
                if has_overall_pass and fail_pages:
                    add(
                        "OVERALL_CONFLICT", "严重", "待测试人员核对",
                        "总体Pass同时存在分项Fail，需核对闭环", name, 1,
                        f"总体结论Pass，分项Fail见PDF第{','.join(map(str, fail_pages))}页。",
                        "补充整改回归或条件放行证据，不能凭总体Pass忽略分项失败。",
                    )
        except ReviewError as error:
            if "总页数超过" in str(error):
                raise
            add(
                "PDF_UNREADABLE", "高", "审核未完成", "PDF无法解析",
                name, 0, str(error), "提交可读取PDF或交人工审核。",
            )
        except (pymupdf.FileDataError, RuntimeError, ValueError) as error:
            add(
                "PDF_UNREADABLE", "高", "审核未完成", "PDF损坏或无法提取",
                name, 0, type(error).__name__, "提交可读取PDF或交人工审核。",
            )
    for label, values in versions.items():
        if len(values) > 1:
            evidence = "；".join(
                f"{version}（{', '.join(f'{PurePosixPath(entry['file']).name} P{entry['page']}' for entry in entries[:4])}）"
                for version, entries in values.items()
            )
            add(
                "VERSION_VARIATION", "中", "待测试人员核对",
                f"附件之间{label}不一致", "跨报告", 0, evidence,
                "确认是否允许不同版本共用测试结论，提供版本矩阵或差异说明。",
                label,
            )
    if scan_pages:
        grouped = {}
        for entry in scan_pages:
            grouped.setdefault(entry["file"], []).append(entry["page"])
        for name, pages in grouped.items():
            for page_number in pages:
                add(
                    "IMAGE_REVIEW_REQUIRED", "中", "审核未完成",
                    "图片/低文本页需要OCR或人工复核", name, page_number,
                    f"PDF第{','.join(map(str, pages))}页可提取文字少，未完成图片细字审核。",
                    "本版本无OCR/视觉模型，人工查看扫描附件、章印和图片，不据此自动通过。",
                )
    for name in skipped:
        add(
            "UNSUPPORTED_FILE", "中", "审核未完成", "存在未审核的非PDF文件",
            name, 0, "仅处理PDF和单层ZIP中的PDF；此文件未解析。",
            "转换为PDF或人工复核；嵌套ZIP也不自动展开。",
        )
    ordered = sorted(findings.values(), key=lambda finding: ({"严重": 0, "高": 1, "中": 2}[finding["severity"]], finding["file"], finding["code"]))
    for index, finding in enumerate(ordered, start=1):
        finding["id"] = f"A{index:03d}"
        finding["pages"].sort()
    incomplete = any(finding["status"] == "审核未完成" for finding in ordered)
    status = "审核未完成，待人工复核" if incomplete else ("发现问题，待人工复核" if ordered else "规则预审未发现问题，待人工签发")
    return {
        "engine_version": ENGINE_VERSION,
        "policy_version": policy["version"],
        "company_default": policy["company"]["chinese"],
        "status": status,
        "automatic_approval": False,
        "expected_model": expected_model,
        "files": inventory,
        "total_pages": total_pages,
        "input_hashes": [{"name": item.name, "sha256": sha256(item.content)} for item in inputs],
        "findings": ordered,
        "severity_counts": dict(Counter(finding["severity"] for finding in ordered)),
        "checked_measurements": checked_measurements,
        "scope": "规则预审：公司字段、型号、版本、报告编号、可确定解析的阈值判定及回归/总分结论提示；不等同于此前人工审核，不含全量OCR、实验真实性或完整规格适用性判断。",
    }
