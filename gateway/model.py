"""The relay to the AI model provider.

Whoever runs the gateway chooses the provider and model. The agent sends only a
conversation, in one neutral shape, and this file translates it into one of two
request formats: "anthropic" (Messages API) or "openai" (chat completions, which
many other providers and local servers also accept).
"""

import json
import re
import sys

import httpx
from pydantic import BaseModel, ConfigDict

DEFAULT_URLS = {"anthropic": "https://api.anthropic.com", "openai": "https://api.openai.com/v1"}
MAX_OUTPUT_TOKENS = 16000


class ModelError(Exception):
    """The provider gave no usable answer."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ToolResult(_Strict):
    id: str
    content: str


class Message(_Strict):
    """Exactly one field is set."""

    user: str | None = None
    # The model's earlier answer, exactly as the relay returned it in "raw".
    assistant: list | dict | None = None
    tool_results: list[ToolResult] | None = None


class Tool(_Strict):
    name: str
    description: str
    parameters: dict


class ModelRequest(_Strict):
    system: str
    messages: list[Message]
    tools: list[Tool]


class ModelRelay:
    def __init__(self, provider, name, key, base_url):
        self.provider, self.name, self._key = provider, name, key
        if not provider:
            if name or key or base_url:
                raise ValueError("MODEL_PROVIDER must be set along with the other MODEL_ settings")
            return
        if provider not in DEFAULT_URLS:
            raise ValueError(f"MODEL_PROVIDER must be one of {sorted(DEFAULT_URLS)}")
        if not name:
            raise ValueError("MODEL_NAME must be set")
        if not key and not base_url:
            raise ValueError("MODEL_API_KEY must be set")  # a local server may not need one
        self._url = (base_url or DEFAULT_URLS[provider]).rstrip("/")
        self._http = httpx.Client(timeout=300)

    @property
    def configured(self):
        return bool(self.provider)

    def ask(self, request):
        """Return (answer for the agent, short text for the log)."""
        ask = self._anthropic if self.provider == "anthropic" else self._openai
        try:
            answer, served_by, tokens = ask(request)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as e:
            raise ModelError(f"unexpected answer from the provider ({type(e).__name__})") from e
        served_by = served_by if re.fullmatch(r"[\w.:/@-]{1,100}", str(served_by)) else "unknown"
        return answer, (f"answered by {served_by}, stop reason {answer['stop']}, "
                        f"{len(answer['tool_calls'])} tool calls, tokens in/out {tokens}")

    def _post(self, path, headers, body):
        try:
            r = self._http.post(self._url + path, headers=headers, json=body)
        except httpx.HTTPError as e:
            raise ModelError(f"no answer from the provider ({type(e).__name__})") from e
        if r.status_code != 200:
            # The detail goes to the container's output, for whoever set it up.
            detail = r.text[:500].replace(self._key, "[key]") if self._key else r.text[:500]
            print(f"model provider error {r.status_code}: {detail}", file=sys.stderr)
            raise ModelError(f"the provider answered HTTP {r.status_code}")
        return r.json()

    def _anthropic(self, request):
        messages = []
        for m in request.messages:
            if m.assistant is not None:
                messages.append({"role": "assistant", "content": m.assistant})
            elif m.tool_results is not None:
                messages.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": t.id, "content": t.content}
                    for t in m.tool_results]})
            else:
                messages.append({"role": "user", "content": m.user})
        # No fallback model is requested, so the model named in the log is the
        # one that was tested. A refusal is returned as a refusal.
        data = self._post("/v1/messages", {
            "x-api-key": self._key, "anthropic-version": "2026-10-21",
        }, {
            "model": self.name, "max_tokens": MAX_OUTPUT_TOKENS, "system": request.system,
            "messages": messages,
            "tools": [{"name": t.name, "description": t.description,
                       "input_schema": t.parameters} for t in request.tools],
        })
        stop = data["stop_reason"]
        blocks = data["content"]
        return {
            "text": "".join(b["text"] for b in blocks if b["type"] == "text"),
            # Tool calls are only complete when the model stopped to make them.
            "tool_calls": [{"id": b["id"], "name": b["name"], "input": b["input"]}
                           for b in blocks if b["type"] == "tool_use" and stop == "tool_use"],
            "stop": str(stop), "raw": blocks,
        }, data.get("model"), f"{data['usage']['input_tokens']}/{data['usage']['output_tokens']}"

    def _openai(self, request):
        messages = [{"role": "system", "content": request.system}]
        for m in request.messages:
            if m.assistant is not None:
                messages.append({**m.assistant, "role": "assistant"})
            elif m.tool_results is not None:
                messages += [{"role": "tool", "tool_call_id": t.id, "content": t.content}
                             for t in m.tool_results]
            else:
                messages.append({"role": "user", "content": m.user})
        data = self._post("/chat/completions",
                          {"Authorization": f"Bearer {self._key}"} if self._key else {}, {
            "model": self.name, "messages": messages,
            "tools": [{"type": "function", "function": {
                "name": t.name, "description": t.description, "parameters": t.parameters,
            }} for t in request.tools],
        })
        choice = data["choices"][0]
        message, stop = choice["message"], choice["finish_reason"]
        calls = []
        for c in message.get("tool_calls") or []:
            if stop != "tool_calls":
                break
            try:
                arguments = json.loads(c["function"]["arguments"])
            except ValueError:
                arguments = None  # the agent tells the model its call was invalid
            calls.append({"id": c["id"], "name": c["function"]["name"], "input": arguments})
        raw = {k: message[k] for k in ("content", "tool_calls", "refusal") if message.get(k)}
        raw.setdefault("content", None)
        usage = data.get("usage") or {}
        return {
            "text": message.get("content") or "", "tool_calls": calls, "stop": str(stop), "raw": raw,
        }, data.get("model"), f"{usage.get('prompt_tokens')}/{usage.get('completion_tokens')}"
