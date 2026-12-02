from copy import deepcopy
import json
import os

from .agent import run_review
from .contracts import validate_request, writeback_values
from .model_port import SemanticClient
from .provider import DeapClient, HttpModelClient, ProviderError


def handle_request(payload, supplied_inputs=None, trusted_round=1, client: SemanticClient | None = None, model_config=None):
    request = deepcopy(validate_request(payload))
    selected_client = client
    provider_error = ""
    mode = request.get("review_mode", "rules")
    if mode in {"semantic", "deap"} and selected_client is None:
        try:
            config_path = model_config or os.environ.get("REVIEW_MODEL_CONFIG")
            if config_path:
                selected_client = HttpModelClient.from_file(config_path)
            elif mode == "deap":
                selected_client = DeapClient()
            else:
                raise ProviderError("请选择模型配置或注入client；语义模式仍需模型接口，规则模式无需")
        except ProviderError as error:
            provider_error = str(error)
    if selected_client is not None and not callable(getattr(selected_client, "review", None)):
        raise ValueError("模型适配器须提供review(system_prompt, context, timeout_seconds)方法")
    result = run_review(
        request,
        supplied_inputs=supplied_inputs,
        client=selected_client,
        trusted_round=trusted_round,
    )
    if provider_error:
        result["provider_configuration_error"] = provider_error
    result["writeback_draft"] = writeback_values(result)
    result["integration"] = {
        "mode": "standalone_callable",
        "form_writeback_executed": False,
        "approval_executed": False,
        "round_source": "服务端可信参数；客户端不得指定轮次",
        "required_checks": [
            "如后续集成平台，由平台验证权限并取得资料",
            "平台采用建议前重读当前附件、型号和哈希，拒绝旧版本",
            "第三次红色仅解除AI拦截转人工，不批准最终流程",
        ],
    }
    result["standalone"] = {
        "frontend": False, "platform_credentials_required": False,
        "persistent_round_tracking": False, "closure_tracking": False,
        "model_configured": selected_client is not None and mode != "rules",
    }
    return result


def handler(event, context=None):
    if isinstance(event, (bytes, bytearray)):
        event = event.decode("utf-8")
    if isinstance(event, str):
        event = json.loads(event)
    return handle_request(event)
