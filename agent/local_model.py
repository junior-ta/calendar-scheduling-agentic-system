"""OpenAI-compatible transport for a server-configured local model."""

from __future__ import annotations

import ipaddress
import json
import math
import os
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from agent.errors import ToolError
from agent.llm import decode_completion, task_prompt


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class LocalEndpoint:
    def __init__(self, base_url: str, model: str = "", *, timeout: float = 45):
        try:
            parsed = urlsplit(base_url)
            host = parsed.hostname
            if (parsed.scheme not in {"http", "https"} or not host or parsed.port == 0
                    or parsed.username is not None or parsed.query or parsed.fragment
                    or any(char.isspace() for char in base_url)):
                raise ValueError()
            if parsed.scheme == "http" and host != "localhost" and not ipaddress.ip_address(host).is_loopback:
                raise ValueError()
            if not math.isfinite(timeout) or timeout <= 0:
                raise ValueError()
        except ValueError:
            raise ToolError("Use a valid API base URL and positive timeout. HTTP requires loopback.",
                            code="local_configuration") from None
        if parsed.scheme == "http" and host == "localhost":
            authority = "127.0.0.1" if parsed.port is None else f"127.0.0.1:{parsed.port}"
            parsed = parsed._replace(netloc=authority)
        self.base_url = parsed.geturl().rstrip("/")
        self.model = model.strip()
        self.timeout = timeout
        self.opener = build_opener(ProxyHandler({}), NoRedirects())

    @classmethod
    def from_environment(cls) -> LocalEndpoint:
        try:
            timeout = float(os.getenv("LOCAL_MODEL_TIMEOUT", "45"))
        except ValueError:
            raise ToolError("LOCAL_MODEL_TIMEOUT must be a positive number.", code="local_configuration") from None
        return cls(os.getenv("LOCAL_MODEL_BASE_URL", "http://127.0.0.1:11434/v1"),
                   os.getenv("LOCAL_MODEL_ID", ""), timeout=timeout)

    def request(self, path: str, body: dict | None = None, *, timeout: float):
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.base_url + path, data=None if body is None else json.dumps(body).encode(),
                          headers=headers)
        try:
            with self.opener.open(request, timeout=timeout) as response:
                raw = response.read(262145)
            if len(raw) > 262144:
                raise ToolError("Local model reply exceeded the size limit.", code="local_response_too_large")
            return json.loads(raw)
        except HTTPError as exc:
            exc.close()
            raise ToolError(f"Local model returned HTTP {exc.code}.", code="local_http_error") from None
        except (URLError, OSError, HTTPException) as exc:
            if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
                raise ToolError("Local model timed out.", code="local_timeout") from None
            raise ToolError("Could not reach the local model endpoint.", code="local_connection") from None
        except ValueError:
            raise ToolError("Local endpoint did not return JSON.", code="bad_llm_json") from None

    def select_model(self) -> str:
        reply = self.request("/models", timeout=min(self.timeout, 3))
        try:
            rows = reply["data"]
            if not isinstance(rows, list):
                raise TypeError()
            ids = sorted({row["id"] for row in rows})
            if any(not isinstance(model_id, str) or not model_id.strip() for model_id in ids):
                raise TypeError()
        except (KeyError, TypeError):
            raise ToolError("Local endpoint returned an invalid model list.", code="local_model_list") from None
        if self.model:
            if self.model not in ids:
                raise ToolError("Configured model is absent from the endpoint's model list.", code="local_model_missing")
            return self.model
        if len(ids) == 1:
            return ids[0]
        if not ids:
            raise ToolError("The local endpoint reports no available models.", code="local_model_missing")
        raise ToolError("Set LOCAL_MODEL_ID to one of: " + ", ".join(ids), code="local_model_selection")

    def create_model(self) -> LocalModel:
        return LocalModel(self, self.model or self.select_model())


class LocalModel:
    def __init__(self, endpoint: LocalEndpoint, model_name: str):
        self.endpoint, self.model_name = endpoint, model_name

    def complete_json(self, task: str, payload: dict) -> dict:
        envelope = self.endpoint.request("/chat/completions", {
            "model": self.model_name,
            "messages": [{"role": "system", "content": task_prompt(task, payload)},
                         {"role": "user", "content": json.dumps(payload)}],
            "temperature": 0,
            "max_tokens": 2048,
        }, timeout=self.endpoint.timeout)
        try:
            return decode_completion(envelope)
        except (ValueError, KeyError, IndexError, TypeError):
            raise ToolError("Local model did not return the required JSON object.", code="bad_llm_json") from None
