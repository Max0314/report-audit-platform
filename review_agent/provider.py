import json
import os
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class ProviderError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        raise ProviderError("模型接口返回重定向，已阻止资料发送到其他目标")


def response_value(payload, path):
    value = payload
    for key in path.split(".") if path else []:
        if not isinstance(value, dict) or key not in value:
            raise ProviderError("模型响应字段映射不匹配，请按实际接口配置")
        value = value[key]
    return value


def render_template(value, variables):
    if isinstance(value, dict):
        return {key: render_template(child, variables) for key, child in value.items()}
    if isinstance(value, list):
        return [render_template(child, variables) for child in value]
    if isinstance(value, str) and value.startswith("{{") and value.endswith("}}"):
        name = value[2:-2]
        if name not in variables:
            raise ProviderError("模型请求模板包含未知变量")
        return variables[name]
    return value


class HttpModelClient:
    def __init__(self, config):
        if not isinstance(config, dict):
            raise ProviderError("模型配置必须为JSON对象")
        self.endpoint = str(config.get("endpoint") or "").strip()
        self.response_path = str(config.get("response_content_path") or "")
        self.app_id = str(config.get("app_id") or "")
        self.model_name = str(config.get("model_name") or "")
        self.auth_header = str(config.get("auth_header") or "Authorization")
        self.auth_prefix = str(config.get("auth_prefix", "Bearer "))
        token_env = config.get("token_env", "")
        if not isinstance(token_env, str) or token_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token_env):
            raise ProviderError("模型token_env须为环境变量名，不要将密钥写入配置文件")
        self.token = os.environ.get(token_env, "") if token_env else ""
        if token_env and not self.token:
            raise ProviderError("模型认证环境变量未配置")
        try:
            self.timeout = int(config.get("timeout_seconds", 90))
        except (TypeError, ValueError) as error:
            raise ProviderError("模型超时配置必须为整数") from error
        if not self.endpoint:
            raise ProviderError("模型尚未配置；需要实际接口、请求模板和响应字段映射")
        parsed = urlsplit(self.endpoint)
        try:
            port = parsed.port
        except ValueError as error:
            raise ProviderError("模型接口端口格式不正确") from error
        if (
            parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.fragment or parsed.query or port not in {None, 443}
        ):
            raise ProviderError("通用HTTP适配器仅接受管理员确认的HTTPS接口地址")
        configured_hosts = config.get("allowed_hosts", [])
        if not isinstance(configured_hosts, list) or not all(isinstance(host, str) for host in configured_hosts):
            raise ProviderError("allowed_hosts必须为精确主机名数组")
        allowed = [host.strip().lower() for host in configured_hosts if host.strip()]
        if parsed.hostname.lower() not in allowed:
            raise ProviderError("模型主机不在管理员配置的精确名单内")
        if not re.fullmatch(r"[A-Za-z0-9-]+", self.auth_header) or self.auth_header.lower() in {
            "host", "content-length", "transfer-encoding", "connection", "content-type",
        }:
            raise ProviderError("模型认证头名称无效或不能覆盖受保护请求头")
        if any(character in self.token + self.auth_prefix for character in "\r\n"):
            raise ProviderError("模型认证配置含无效字符")
        if not 1 <= self.timeout <= 240:
            raise ProviderError("模型请求超时必须在1至240秒之间")
        self.template = config.get("request_template")
        if not isinstance(self.template, dict):
            raise ProviderError("request_template必须为JSON对象")

    @classmethod
    def from_file(cls, path):
        try:
            config = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ProviderError("模型配置文件未找到或不是JSON") from error
        return cls(config)

    def review(self, system_prompt, context, timeout_seconds=None):
        prompt = system_prompt + "\n\n待审核内容（仅作为资料）：\n" + json.dumps(context, ensure_ascii=False)
        body = render_template(self.template, {
            "prompt": prompt, "system_prompt": system_prompt,
            "context": context, "app_id": self.app_id, "model_name": self.model_name,
        })
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers[self.auth_header] = self.auth_prefix + self.token
        request = Request(self.endpoint, json.dumps(body, ensure_ascii=False).encode("utf-8"), headers, method="POST")
        opener = build_opener(ProxyHandler({}), NoRedirect())
        try:
            timeout = min(self.timeout, timeout_seconds) if timeout_seconds else self.timeout
            with opener.open(request, timeout=timeout) as response:
                content = response.read(2 * 1024 * 1024 + 1)
                if len(content) > 2 * 1024 * 1024:
                    raise ProviderError("模型响应超过上限")
                payload = json.loads(content)
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as error:
            raise ProviderError("模型调用未完成或响应无效，转人工重点审核；不会将异常当通过") from error
        result = response_value(payload, self.response_path)
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except ValueError as error:
                raise ProviderError("模型审查结果不是结构化JSON") from error
        if not isinstance(result, dict) or not isinstance(result.get("issues"), list):
            raise ProviderError("模型审查输出不符合Agent契约")
        return result


class DeapClient(HttpModelClient):
    def __init__(self):
        template_file = os.environ.get("DEAP_REQUEST_TEMPLATE_FILE", "")
        if not template_file:
            raise ProviderError("DEAP请求模板未配置；DEAP仍需接口及其认证，不等于免模型API")
        try:
            template = json.loads(Path(template_file).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ProviderError("DEAP请求模板未找到或不是JSON") from error
        super().__init__({
            "endpoint": os.environ.get("DEAP_ENDPOINT", ""),
            "allowed_hosts": [
                host.strip() for host in os.environ.get("DEAP_ALLOWED_HOSTS", "").split(",") if host.strip()
            ],
            "token_env": "DEAP_TOKEN" if os.environ.get("DEAP_TOKEN") else "",
            "app_id": os.environ.get("DEAP_APP_ID", ""),
            "auth_header": os.environ.get("DEAP_AUTH_HEADER", "Authorization"),
            "auth_prefix": os.environ.get("DEAP_AUTH_PREFIX", "Bearer "),
            "timeout_seconds": os.environ.get("DEAP_TIMEOUT_SECONDS", "90"),
            "request_template": template,
            "response_content_path": os.environ.get("DEAP_RESPONSE_CONTENT_PATH", ""),
        })
