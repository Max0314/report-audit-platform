from collections import Counter
from datetime import datetime, timezone
import json
from pathlib import Path

from .engine import sha256


ROOT = Path(__file__).resolve().parent
SCHEMA_VERSION = "hardware-review.v1"
AGENT_VERSION = "2.1.0"


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def fingerprint(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def validate_request(request):
    if not isinstance(request, dict):
        raise ValueError("请求必须是JSON对象")
    forbidden = {
        "review_round", "trusted_review_round", "closed", "closure_status",
        "approval_granted", "route", "workflow_action",
    }
    if forbidden & request.keys():
        raise ValueError("请求不得自行指定审查轮次、闭环或审批结果")
    if not isinstance(request.get("request_id"), str) or not 1 <= len(request["request_id"]) <= 200:
        raise ValueError("缺少有效字段：request_id")
    for key in ("business_id", "app_id", "form_id", "form_instance_id"):
        if key in request and (not isinstance(request[key], str) or len(request[key]) > 200):
            raise ValueError(f"可选上下文字段格式不正确：{key}")
    for key in ("title", "product_model"):
        if key in request and (not isinstance(request[key], str) or len(request[key]) > 300):
            raise ValueError(f"字段格式不正确：{key}")
    if request.get("review_mode", "rules") not in {"rules", "semantic", "deap"}:
        raise ValueError("review_mode仅允许rules、semantic或兼容模式deap")
    if not all(isinstance(request.get(key, []), list) for key in ("attachments", "documents")):
        raise ValueError("attachments及documents必须是数组")
    if len(request.get("attachments", [])) + len(request.get("documents", [])) > 150:
        raise ValueError("输入文档数量超过上限")
    if len(json.dumps(request, ensure_ascii=False)) > 280 * 1024 ** 2:
        raise ValueError("请求数据超过上限")
    return request


def flow_decision(issues, review_round, execution_error=False, incomplete=False):
    red = any(issue["risk_level"] == "red" and not issue["closed"] for issue in issues)
    yellow = any(issue["risk_level"] == "yellow" and not issue["closed"] for issue in issues)
    if execution_error:
        code, reason = "MANUAL_REVIEW", "审查异常，转人工重点核验"
    elif red and review_round >= 3:
        code, reason = "MANUAL_REVIEW", "第三次仍有红色风险，解除AI重复拦截；保留风险并转人工"
    elif red:
        code, reason = "RETURN_FOR_CORRECTION", "发现确定性文档矛盾，建议退回修改并重审"
    elif incomplete:
        code, reason = "MANUAL_REVIEW", "资料或AI覆盖不完整，不能静默当作通过"
    elif yellow:
        code, reason = "CONTINUE_WITH_WARNING", "黄色预警随单进入后续人工节点"
    else:
        code, reason = "CONTINUE_TO_HUMAN", "已实现规则未发现红黄问题，进入后续人工节点"
    return {
        "code": code, "reason": reason,
        "manual_focus": code == "MANUAL_REVIEW" or incomplete,
        "ai_interception_released": bool(red and review_round >= 3),
        "approval_granted": False, "workflow_action_executed": False,
        "apply_only_if_current_revision": True,
    }


def finalize(result):
    counts = Counter(issue["risk_level"] for issue in result["issues"] if not issue["closed"])
    result["counts"] = {level: counts.get(level, 0) for level in ("red", "yellow", "blue")}
    result["risk_level"] = "red" if counts.get("red") else (
        "yellow" if counts.get("yellow") or result["coverage"]["partial"] else "blue"
    )
    result["route"] = flow_decision(
        result["issues"], result["review_round"],
        result["execution_status"] == "error", result["coverage"]["partial"],
    )
    result["final_approval"] = False
    return result


def writeback_values(result):
    return {
        "reviewId": result["review_id"],
        "reviewStatus": result["execution_status"],
        "riskLevel": result["risk_level"],
        "redCount": result["counts"]["red"],
        "yellowCount": result["counts"]["yellow"],
        "blueCount": result["counts"]["blue"],
        "reviewRound": result["review_round"],
        "reviewSummary": result["summary"],
        "issueListJson": json.dumps(result["issues"], ensure_ascii=False),
        "routeSuggestion": result["route"]["code"],
        "manualFocus": result["route"]["manual_focus"],
        "inputRevision": result["input_revision"],
        "latestJob": result.get("current_for_instance", False),
        "condition": "必须重读宜搭当前附件/型号并确认inputRevision匹配，才可回写或采用建议",
        "finalApproval": False,
    }
