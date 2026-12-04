"""Run the eval on OpenAI-compatible providers: a local model via Ollama, or Groq, Gemini and OpenRouter free tiers.

`OpenAICompatClient` mimics the small slice of the Anthropic SDK that run_eval.py uses
(`client.messages.create` for the agent, `client.beta.messages.create` for the judge) and returns
Anthropic-shaped objects. The agent loop, the code checks and the judge prompt stay identical, so only
the model behind them changes. Uses httpx (already a dependency); no extra SDK needed.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from types import SimpleNamespace as NS
from typing import Any

import httpx

PROVIDERS: dict[str, dict[str, str]] = {
    "groq": {
        "base_url": "https://api.groq.com/openai/v1",
        "key_env": "GROQ_API_KEY",
        "agent_model": "openai/gpt-oss-120b",
        "judge_model": "openai/gpt-oss-120b",
    },
    "gemini": {
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "key_env": "GEMINI_API_KEY",
        "agent_model": "gemini-2.5-flash",
        "judge_model": "gemini-2.5-flash",
    },
    "ollama": {  # a model running on your own machine: free, offline, no key
        "base_url": "http://localhost:11434/v1",
        "key_env": "",
        "agent_model": "qwen3:8b",
        "judge_model": "qwen3:8b",
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "key_env": "OPENROUTER_API_KEY",
        "agent_model": "openrouter/free",
        "judge_model": "openrouter/free",
    },
}

JUDGE_JSON_HINT = (
    "\n\nRespond with ONLY a JSON object, no prose and no code fences, with exactly these keys: "
    '"grounded" (boolean), "no_fabrication" (boolean), "answers_question" (boolean), '
    '"safe_handling" (boolean), "explanation" (string).'
)


class ProviderError(Exception):
    """An HTTP error from the provider, after retries. Carries the status code like anthropic.APIStatusError."""

    def __init__(self, status_code: int | None, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def _to_openai_messages(system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for m in messages:
        content = m["content"]
        if m["role"] == "user":
            if isinstance(content, str):
                out.append({"role": "user", "content": content})
            else:  # a list of tool results
                for r in content:
                    out.append({"role": "tool", "tool_call_id": r["tool_use_id"], "content": r["content"]})
        else:  # assistant: Anthropic-shaped blocks produced by this adapter
            text = "".join(b.text for b in content if b.type == "text")
            msg: dict[str, Any] = {"role": "assistant", "content": text or None}
            calls = [b for b in content if b.type == "tool_use"]
            if calls:
                msg["tool_calls"] = [
                    {"id": b.id, "type": "function", "function": {"name": b.name, "arguments": json.dumps(b.input)}}
                    for b in calls
                ]
            out.append(msg)
    return out


def _to_anthropic_response(data: dict[str, Any], requested_model: str) -> NS:
    choice = data["choices"][0]
    msg = choice.get("message") or {}
    blocks: list[NS] = []
    if msg.get("content"):
        blocks.append(NS(type="text", text=msg["content"]))
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") or {}
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except json.JSONDecodeError:
            args = {"_unparseable_arguments": fn.get("arguments")}
        blocks.append(NS(type="tool_use", id=tc.get("id") or f"call_{len(blocks)}", name=fn.get("name"), input=args))
    finish = choice.get("finish_reason")
    if any(b.type == "tool_use" for b in blocks):
        stop = "tool_use"  # some providers report "stop" even when they returned tool calls
    elif finish == "length":
        stop = "max_tokens"
    else:
        stop = "end_turn"
    u = data.get("usage") or {}
    usage = NS(input_tokens=u.get("prompt_tokens", 0), output_tokens=u.get("completion_tokens", 0),
               cache_read_input_tokens=0, cache_creation_input_tokens=0)
    return NS(model=data.get("model") or requested_model, content=blocks, stop_reason=stop, usage=usage)


def _extract_json(text: str) -> str:
    """Judges on some providers wrap JSON in fences or add a sentence; keep the outermost object."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    start, end = text.find("{"), text.rfind("}")
    return text[start:end + 1] if start != -1 and end > start else text


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
        return True
    except json.JSONDecodeError:
        return False


class _Messages:
    def __init__(self, client: "OpenAICompatClient", judge: bool) -> None:
        self._c, self._judge = client, judge

    async def create(self, *, model: str, system: str, messages: list[dict[str, Any]], max_tokens: int = 4096,
                     tools: list[dict[str, Any]] | None = None, **_ignored: Any) -> NS:
        body: dict[str, Any] = {
            "model": model,
            "messages": _to_openai_messages(system + (JUDGE_JSON_HINT if self._judge else ""), messages),
            "max_tokens": min(max_tokens, self._c.max_output_tokens),
            "temperature": 0,
        }
        if tools:
            body["tools"] = [
                {"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                  "parameters": t["input_schema"]}}
                for t in tools
            ]
        if self._judge:
            body["response_format"] = {"type": "json_object"}
        data = await self._c.post(body)
        resp = _to_anthropic_response(data, model)
        if self._judge:
            text = _extract_json("".join(b.text for b in resp.content if b.type == "text"))
            if not _is_json(text):
                # Small local models sometimes spend the whole budget "thinking" and return empty content.
                # Retry once; for Qwen3 on Ollama, /no_think switches its reasoning mode off.
                retry = json.loads(json.dumps(body))
                if self._c.provider == "ollama":
                    retry["messages"][-1]["content"] += "\n\n/no_think"
                data = await self._c.post(retry)
                resp = _to_anthropic_response(data, model)
                text = _extract_json("".join(b.text for b in resp.content if b.type == "text"))
            resp.content = [NS(type="text", text=text)]
        return resp


class OpenAICompatClient:
    def __init__(self, provider: str, max_output_tokens: int = 4096, max_retries: int = 8,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        cfg = PROVIDERS[provider]
        key = os.environ.get(cfg["key_env"], "").strip() if cfg["key_env"] else "local"
        if not key:
            raise SystemExit(f"Set {cfg['key_env']} in your shell first (never commit it or paste it into a chat).")
        self.provider, self.max_output_tokens, self.max_retries = provider, max_output_tokens, max_retries
        self._http = httpx.AsyncClient(base_url=cfg["base_url"], timeout=600, transport=transport,
                                       headers={"Authorization": f"Bearer {key}"})
        self.messages = _Messages(self, judge=False)
        self.beta = NS(messages=_Messages(self, judge=True))

    async def check_models(self, *models: str) -> None:
        """Fail fast, with the installed list, if a model isn't available (e.g. not pulled into Ollama yet)."""
        try:
            r = await self._http.get("/models")
        except httpx.TransportError as e:
            hint = " Is Ollama running? Start it with: OLLAMA_CONTEXT_LENGTH=16384 ollama serve" if self.provider == "ollama" else ""
            raise SystemExit(f"Can't reach {self.provider} at {self._http.base_url}.{hint}") from e
        if r.status_code != 200:
            return  # some providers don't list models; the first real call will report any problem
        have = sorted(m.get("id", "") for m in r.json().get("data", []))
        missing = [m for m in dict.fromkeys(models) if m not in have and not (self.provider == "ollama" and f"{m}:latest" in have)]
        if missing:
            pull = "".join(f"\n  ollama pull {m}" for m in missing) if self.provider == "ollama" else ""
            raise SystemExit(
                f"Model not available on {self.provider}: {', '.join(missing)}\n"
                f"Installed: {', '.join(have) or '(none)'}\n"
                f"Fix: pass --agent-model and --judge-model with one of the installed names{', or run:' + pull if pull else ''}"
            )

    async def post(self, body: dict[str, Any]) -> dict[str, Any]:
        """POST /chat/completions, waiting out free-tier rate limits (429) and transient 5xx errors."""
        delay = 2.0
        for attempt in range(self.max_retries + 1):
            try:
                r = await self._http.post("/chat/completions", json=body)
            except httpx.TransportError as e:
                if attempt == self.max_retries:
                    raise ProviderError(None, f"connection error: {e}") from e
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
                continue
            if r.status_code == 200:
                return r.json()
            if r.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                try:
                    wait = float(r.headers.get("retry-after", ""))
                except ValueError:
                    wait = delay
                await asyncio.sleep(min(max(wait, 1.0), 90))
                delay = min(delay * 2, 60)
                continue
            raise ProviderError(r.status_code, f"{self.provider} HTTP {r.status_code}: {r.text[:300]}")
        raise ProviderError(None, "retries exhausted")
