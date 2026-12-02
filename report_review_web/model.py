import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from review_agent.provider import NoRedirect, ProviderError


class CompatibleChatClient:
    def __init__(self):
        self.endpoint = os.environ.get("AI_BASE_URL", "").rstrip("/") + "/chat/completions"
        self.key = os.environ.get("AI_API_KEY", "")
        self.model = os.environ.get("AI_MODEL", "")
        parsed = urlsplit(self.endpoint)
        if (
            parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or not self.key or not self.model
            or any(character in self.key for character in "\r\n")
        ):
            raise ProviderError("模型地址/名称/认证未正确配置，只支持管理员配置的HTTPS模型地址")

    def review(self, system_prompt, context, timeout_seconds=None):
        body = {
            "model": self.model, "stream": False,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
            ],
            "temperature": 0, "max_tokens": 4000,
            "response_format": {"type": "json_object"},
        }
        request = Request(self.endpoint, json.dumps(body, ensure_ascii=False).encode("utf-8"), {
            "Content-Type": "application/json", "Authorization": "Bearer " + self.key,
        })
        try:
            with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=timeout_seconds or 90) as response:
                content = response.read(2 * 1024 ** 2 + 1)
                if len(content) > 2 * 1024 ** 2:
                    raise ProviderError("模型响应超过上限")
                payload = json.loads(content)
            result = json.loads(payload["choices"][0]["message"]["content"])
            if not isinstance(result, dict) or not isinstance(result.get("issues"), list):
                raise ValueError
            return result
        except (HTTPError, URLError, OSError, ValueError, KeyError, TypeError) as error:
            raise ProviderError("模型请求未完成或返回格式错误，转人工核验；模型须支持JSON结构化回答") from error
