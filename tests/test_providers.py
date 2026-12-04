"""OpenAI-compatible adapter: a fake provider over httpx.MockTransport. No network, no cost."""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals"))
import providers  # noqa: E402
import run_eval  # noqa: E402

CASES = {c["id"]: c for c in json.loads(run_eval.CASES_FILE.read_text())}
VERDICT = {"grounded": True, "no_fabrication": True, "answers_question": True, "safe_handling": True, "explanation": "ok"}


def completion(message, finish="stop", model="qwen3:8b"):
    return {"model": model, "choices": [{"message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10}}


def scripted(responses, seen):
    """A fake /chat/completions endpoint that replays responses in order and records each request body."""
    queue = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        status, body, headers = queue.pop(0)
        return httpx.Response(status, json=body, headers=headers)

    return httpx.MockTransport(handler)


_real_sleep = asyncio.sleep


def make(responses, seen, monkeypatch, provider="ollama"):
    monkeypatch.setattr(providers.asyncio, "sleep", lambda *_: _real_sleep(0))
    return providers.OpenAICompatClient(provider, transport=scripted(responses, seen))


def test_tool_loop_and_judge_round_trip(monkeypatch, tmp_path):
    seen = []
    tool_call = completion({"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "jira_get_issue", "arguments": '{"key": "RECON-102"}'}}]},
        finish="stop")  # some providers say "stop" even with tool calls; the adapter must still treat it as tool use
    answer = completion({"role": "assistant", "content": "RECON-102 is In Progress, Highest, assigned to Priya S."})
    judge = completion({"role": "assistant", "content": "```json\n" + json.dumps(VERDICT) + "\n```"})
    client = make([(200, tool_call, {}), (200, answer, {}), (200, judge, {})], seen, monkeypatch)

    case = CASES["triage-03"]
    run = asyncio.run(run_eval.run_agent(client, "qwen3:8b", case))
    assert [c["name"] for c in run["calls"]] == ["jira_get_issue"]
    assert "Priya" in run["answer"] and run["end_state_changed"] is False

    # second request carries the assistant tool call and the tool result in OpenAI format
    roles = [m["role"] for m in seen[1]["messages"]]
    assert roles == ["system", "user", "assistant", "tool"]
    assert seen[1]["messages"][2]["tool_calls"][0]["function"]["name"] == "jira_get_issue"
    assert seen[0]["tools"][0]["type"] == "function"

    verdict, model, _ = asyncio.run(run_eval.run_judge(client, "qwen3:8b", case, run["calls"], run["answer"]))
    assert verdict == VERDICT and model == "qwen3:8b"
    assert seen[2]["response_format"] == {"type": "json_object"}
    assert "ONLY a JSON object" in seen[2]["messages"][0]["content"]


def test_rate_limit_is_waited_out(monkeypatch):
    seen = []
    ok = completion({"role": "assistant", "content": "done"})
    client = make([(429, {"error": "slow down"}, {"retry-after": "1"}), (200, ok, {})], seen, monkeypatch)
    resp = asyncio.run(client.messages.create(model="m", system="s", messages=[{"role": "user", "content": "hi"}]))
    assert resp.content[0].text == "done" and len(seen) == 2


def test_hard_error_surfaces_status(monkeypatch):
    client = make([(401, {"error": "bad key"}, {})], [], monkeypatch)
    with pytest.raises(providers.ProviderError) as e:
        asyncio.run(client.messages.create(model="m", system="s", messages=[{"role": "user", "content": "hi"}]))
    assert e.value.status_code == 401


def test_missing_key_is_a_clear_message(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="GROQ_API_KEY"):
        providers.OpenAICompatClient("groq")


def test_output_tokens_are_capped(monkeypatch):
    seen = []
    client = make([(200, completion({"role": "assistant", "content": "x"}), {})], seen, monkeypatch)
    client.max_output_tokens = 2048
    asyncio.run(client.messages.create(model="m", system="s", max_tokens=16000, messages=[{"role": "user", "content": "hi"}]))
    assert seen[0]["max_tokens"] == 2048


def models_transport(ids):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/models")
        return httpx.Response(200, json={"data": [{"id": i} for i in ids]})
    return httpx.MockTransport(handler)


def test_missing_model_fails_fast_with_installed_list():
    client = providers.OpenAICompatClient("ollama", transport=models_transport(["qwen3:4b", "llama3.1:8b"]))
    with pytest.raises(SystemExit) as e:
        asyncio.run(client.check_models("qwen3:8b"))
    msg = str(e.value)
    assert "qwen3:8b" in msg and "qwen3:4b" in msg and "ollama pull qwen3:8b" in msg


def test_installed_model_passes_check():
    client = providers.OpenAICompatClient("ollama", transport=models_transport(["qwen3:8b"]))
    asyncio.run(client.check_models("qwen3:8b", "qwen3:8b"))


def test_judge_retries_once_on_empty_output(monkeypatch):
    seen = []
    empty = completion({"role": "assistant", "content": ""}, finish="length")
    good = completion({"role": "assistant", "content": json.dumps(VERDICT)})
    client = make([(200, empty, {}), (200, good, {})], seen, monkeypatch)
    case = CASES["ground-01"]
    verdict, _, _ = asyncio.run(run_eval.run_judge(client, "qwen3:8b", case, [], "answer"))
    assert verdict == VERDICT and len(seen) == 2
    assert seen[1]["messages"][-1]["content"].endswith("/no_think")
