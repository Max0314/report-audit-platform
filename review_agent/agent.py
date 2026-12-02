import json

from .contracts import AGENT_VERSION, ROOT, SCHEMA_VERSION, finalize, fingerprint, timestamp, validate_request
from .engine import PDF_LOCK, ReviewError, normalized, review_files, sha256
from .ingestion import load_inputs, parsed_documents, parsed_rules, pdf_documents
from .provider import ProviderError
from .semantic_review import review_semantics


CODE_TO_RULE = {
    "COMPANY_CONFIRM": "HW-COMPANY-001", "COMPANY_MISMATCH": "HW-COMPANY-002",
    "COMPANY_FOOTER": "HW-COMPANY-001", "COMPANY_ADDRESS": "HW-COMPANY-001",
    "NUMERIC_VERDICT": "HW-DATA-001", "REGRESSION_EMPTY": "HW-RESULT-001",
    "OVERALL_CONFLICT": "HW-RESULT-001", "REPORT_ID_CONFLICT": "HW-ID-001",
    "MODEL_MISMATCH": "HW-VERSION-001", "VERSION_VARIATION": "HW-VERSION-001",
    "TEMPLATE_TERM": "HW-VERSION-001",
}


def unavailable_finding(name, message):
    return {
        "code": "INPUT_UNAVAILABLE", "status": "审核未完成", "title": "缺少可审核内容",
        "file": name, "pages": [], "evidence": message,
        "recommendation": "连接器取得原件或带页码解析内容；扫描资料需OCR或人工核验。",
        "origin": "agent",
    }


def run_review(request, supplied_inputs=None, client=None, trusted_round=1):
    validate_request(request)
    if type(trusted_round) is not int or not 1 <= trusted_round <= 1000:
        raise ValueError("后端可信审查轮数不正确")
    policy = json.loads((ROOT / "policy.json").read_text(encoding="utf-8"))
    knowledge = json.loads((ROOT / "knowledge.json").read_text(encoding="utf-8"))
    findings = []
    documents = []
    input_hashes = []
    error_message = ""
    coverage = {"mode": request.get("review_mode", "rules"), "partial": False, "ocr_by_agent": False}
    try:
        inputs, unresolved = load_inputs(request, supplied_inputs, policy)
        input_hashes = [{"name": source.name, "sha256": sha256(source.content)} for source in inputs]
        if inputs:
            with PDF_LOCK:
                report = review_files(inputs, policy, request.get("product_model", ""))
            findings.extend({**finding, "origin": "deterministic_tools"} for finding in report["findings"])
            coverage["partial"] = any(finding["status"] == "审核未完成" for finding in findings)
            documents = pdf_documents(inputs, policy)
        parsed = parsed_documents(request, len(documents) + 1, policy)
        if sum(document["page_count"] for document in documents + parsed) > policy["maximum_pages"]:
            raise ReviewError("文档总页数超过上限")
        documents.extend(parsed)
        if len(documents) > policy["maximum_files"] or len({document["name"] for document in documents}) != len(documents):
            raise ValueError("文档数过多或原件和解析文档重名，不能重复审查同一名称")
        findings.extend(parsed_rules(parsed, policy, request.get("product_model", "")))
        parsed_names = {document["name"] for document in parsed}
        for name in unresolved:
            if name not in parsed_names:
                findings.append(unavailable_finding(name, "只收到附件元数据，尚未取得可核验正文。"))
        if not documents:
            findings.append(unavailable_finding("输入资料", "表单标题和附件列表不能替代报告审查。"))
        for document in parsed:
            if document.get("pages_missing") or any(page["needs_visual_review"] for page in document["pages"]):
                findings.append(unavailable_finding(document["name"], "连接器文字缺页、来源未核验或存在低文本页。"))
        coverage["partial"] = coverage["partial"] or any(
            finding["status"] == "审核未完成" for finding in findings
        ) or any(
            document.get("parse_error") or document.get("pages_missing")
            or any(page["needs_visual_review"] or page["truncated"] for page in document["pages"])
            for document in documents
        )
        coverage.update({
            "original_document_count": len(documents) - len(parsed),
            "connector_document_count": len(parsed),
            "original_hash_verification": "原件由Agent计算；连接器文字及其SHA由企业解析链路保证",
            "rule_scope": "字段、可解析阈值、报告编号、版本和闭环提示；并非完整规格或真实性鉴定",
        })
        if request.get("review_mode", "rules") in {"semantic", "deap"}:
            if client is None:
                raise ProviderError("语义模型未配置，不能宣称完成AI语义审核；已有规则结果保留")
            semantic, semantic_coverage = review_semantics(documents, knowledge, policy, client)
            findings.extend(semantic)
            coverage["semantic"] = semantic_coverage
            coverage["partial"] = coverage["partial"] or semantic_coverage["partial"]
    except (ValueError, ReviewError, ProviderError, OSError) as error:
        error_message = str(error)
        coverage["partial"] = True
        findings.append(unavailable_finding("审查链路", error_message))
    by_name = {document["name"]: document for document in documents}
    rule_map = {rule["id"]: rule for rule in knowledge["rules"]}
    issues = []
    seen = set()
    for finding in findings:
        code = finding["code"]
        risk = "yellow"
        if code in {"NUMERIC_VERDICT", "REPORT_ID_CONFLICT"}:
            risk = "red"
        if code == "COMPANY_MISMATCH" and "四川长虹新网络科技有限责任公司" in normalized(finding["evidence"]):
            risk = "red"
        if finding.get("origin") in {"semantic_model", "deap"}:
            risk = "yellow"
        document = by_name.get(finding["file"], {})
        rule_id = finding.get("rule_id") or CODE_TO_RULE.get(code, "HW-COVERAGE-001")
        digest = fingerprint({
            "rule": rule_id, "file": finding["file"], "pages": finding["pages"],
            "evidence": normalized(finding["evidence"]), "document_hash": document.get("sha256", ""),
        })
        if digest in seen:
            continue
        seen.add(digest)
        issues.append({
            "id": "ISS-" + digest[:16], "fingerprint": digest,
            "risk_level": risk, "rule_id": rule_id, "rule_basis": rule_map[rule_id]["rule"],
            "title": finding["title"],
            "location": {
                "document_id": document.get("id", ""), "file_name": finding["file"],
                "pdf_pages": finding["pages"], "sha256": document.get("sha256", ""),
            },
            "quote": finding["evidence"], "explanation": finding.get("explanation", finding["status"]),
            "recommendation": finding["recommendation"], "source": finding.get("origin", "deterministic_tools"),
            "closed": False, "closure_status": "open", "requires_human_verification": True,
        })
    revision = fingerprint({
        "inputs": input_hashes,
        "documents": [{key: document[key] for key in ("name", "sha256", "pages")} for document in documents],
        "title": request.get("title", ""), "product_model": request.get("product_model", ""),
    })
    result = {
        "schema_version": SCHEMA_VERSION, "agent_version": AGENT_VERSION,
        "review_id": "RV-" + fingerprint({
            "request": request["request_id"], "instance": request.get("form_instance_id", ""),
            "revision": revision, "policy": policy["version"],
        })[:20],
        "request_id": request["request_id"], "business_id": request.get("business_id", ""),
        "app_id": request.get("app_id", ""), "form_id": request.get("form_id", ""),
        "form_instance_id": request.get("form_instance_id", ""),
        "review_round": trusted_round, "created_at": timestamp(), "input_revision": revision,
        "policy_version": policy["version"], "knowledge_version": knowledge["version"],
        "execution_status": "error" if error_message else ("partial" if coverage["partial"] else "completed"),
        "summary": f"硬件资料前置审查：{len(documents)}份报告，{len(issues)}项提示；"
        + ("存在覆盖缺口或异常，转人工核验。" if coverage["partial"] else "结果交后续人工节点确认。"),
        "issues": issues, "coverage": coverage,
        "documents": [
            {key: value for key, value in document.items() if key != "pages"} | {
                "parsed_pages": len(document["pages"]),
                "visual_review_pages": [page["page"] for page in document["pages"] if page["needs_visual_review"]],
            } for document in documents
        ],
        "input_hashes": input_hashes, "error": error_message,
        "audit_steps": [
            "request_validation", "safe_parsing", "deterministic_tools",
            "semantic_rule_retrieval_if_enabled", "quote_validation",
            "risk_normalization", "workflow_recommendation",
        ],
    }
    return finalize(result)
