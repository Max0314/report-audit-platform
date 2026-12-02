import time

from .contracts import ROOT
from .engine import normalized
from .provider import ProviderError


def retrieve_rules(pages, knowledge):
    text = "\n".join(page["text"] for page in pages).lower()
    scored = []
    for rule in knowledge["rules"]:
        hits = sum(keyword.lower() in text for keyword in rule["keywords"])
        if hits:
            scored.append((hits, rule))
    return [
        rule for hits, rule in sorted(scored, key=lambda entry: (-entry[0], entry[1]["id"]))[:8]
    ]


def review_semantics(documents, knowledge, policy, client, budget_seconds=180):
    candidates = [
        {"document_id": document["id"], "file": document["name"], **page}
        for document in documents for page in document["pages"]
        if len(normalized(page["text"])) >= 80
    ]
    batches = []
    current = []
    size = 0
    for page in candidates[:80]:
        selected = {**page, "text": page["text"][:12000]}
        if current and size + len(selected["text"]) > 20000:
            batches.append(current)
            current, size = [], 0
        current.append(selected)
        size += len(selected["text"])
    if current:
        batches.append(current)
    batches = batches[:16]
    lookup = {
        (document["id"], page["page"]): page["text"]
        for document in documents for page in document["pages"]
    }
    inventory = {document["id"]: document for document in documents}
    rule_ids = {rule["id"] for rule in knowledge["rules"]}
    findings = []
    rejected = 0
    processed = 0
    truncated = False
    deadline = time.monotonic() + budget_seconds
    prompt = (ROOT / "prompts" / "hardware_reviewer.txt").read_text(encoding="utf-8")
    for batch in batches:
        remaining = deadline - time.monotonic()
        if remaining <= 1:
            break
        try:
            result = client.review(prompt, {
                "company_default": policy["company"],
                "confirmation_names": policy["confirmation_names"],
                "inventory": [
                    {
                        "id": document["id"], "name": document["name"],
                        "sha256": document["sha256"], "page_count": document["page_count"],
                    } for document in documents
                ],
                "knowledge_chunks": retrieve_rules(batch, knowledge),
                "pages": batch,
            }, timeout_seconds=min(90, remaining))
        except ProviderError:
            raise
        except Exception as error:
            raise ProviderError(
                f"语义客户端异常（{type(error).__name__}），本轮AI未完成，转人工核验"
            ) from error
        if not isinstance(result, dict) or not isinstance(result.get("issues"), list):
            raise ProviderError("语义模型未返回预期的结构化问题数组")
        allowed = {(page["document_id"], page["page"]) for page in batch}
        rejected += max(0, len(result["issues"]) - 12)
        for proposal in result["issues"][:12]:
            if not isinstance(proposal, dict):
                rejected += 1
                continue
            document_id = proposal.get("document_id")
            pages = proposal.get("pages")
            quote = proposal.get("quote")
            fields = [proposal.get("title"), quote, proposal.get("explanation"), proposal.get("recommendation")]
            rule_id = proposal.get("rule_id")
            if (
                not isinstance(document_id, str) or not isinstance(pages, list) or len(pages) != 1
                or type(pages[0]) is not int or (document_id, pages[0]) not in allowed
                or not isinstance(rule_id, str) or rule_id not in rule_ids
                or not all(isinstance(field, str) and field.strip() for field in fields)
                or not 10 <= len(normalized(quote)) <= 300
                or normalized(quote) not in normalized(lookup[(document_id, pages[0])])
            ):
                rejected += 1
                continue
            findings.append({
                "code": "MODEL_SEMANTIC", "rule_id": rule_id,
                "status": "AI建议待人工核实", "title": proposal["title"][:120],
                "file": inventory[document_id]["name"], "pages": pages,
                "evidence": quote[:500], "explanation": proposal["explanation"][:1000],
                "recommendation": proposal["recommendation"][:1000], "origin": "semantic_model",
            })
        processed += len(batch)
        truncated = truncated or any(
            len(lookup[(page["document_id"], page["page"])]) > len(page["text"]) for page in batch
        )
    return findings, {
        "mode": "semantic", "eligible_pages": len(candidates), "reviewed_pages": processed,
        "partial": not candidates or processed < len(candidates) or truncated or rejected > 0,
        "rejected_proposals": rejected, "cross_report_scope": "同批文字和共享目录；不保证全部跨报告关系",
        "knowledge_retrieval": "本地关键词规则切片召回；外部知识库/向量检索可由模型适配器扩展，本版不包含",
    }
