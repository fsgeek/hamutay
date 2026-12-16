"""Levadura's launch ceiling and per-request accounting, at the JSONL boundary."""

import json
from pathlib import Path

import pytest

from hamutay import heartbeat
from hamutay.context_policy import ContextPolicy
from hamutay.taste_open import OpenTasteSession
from hamutay.window import TruncatedReply
from test_anthropic_direct_validation import MODEL, ScriptedClient, response
from test_context_ceiling import _backend, _tool_call, _turn


def last_record(log):
    return json.loads(Path(log).read_text().splitlines()[-1])


@pytest.mark.parametrize("explicit", [False, True], ids=["provider-default", "explicit"])
def test_direct_ceiling_controls_next_tool_offer(tmp_path, monkeypatch, explicit):
    log = tmp_path / "session.jsonl"
    argv = ["--log-path", str(log), "--project-root", str(tmp_path), "--provider",
            "anthropic", "--model", MODEL, "--wake-mode", "natural", "--no-persist"]
    previous = {"model": MODEL, "provider": "anthropic", "context_limit": 65536}
    log.write_text(json.dumps({"cycle": 1, "state": {"cycle": 1}, "launch": previous}) + "\n")
    args = heartbeat.build_parser().parse_args(argv + (["--context-limit", "64000"] if explicit else []))
    assert heartbeat.latest_context_observation(
        log, model=MODEL, provider="anthropic", base_url=args.base_url,
    ) == (65536, None)
    monkeypatch.setattr(heartbeat, "source_note", lambda root: "offline")
    events = []
    monkeypatch.setattr(heartbeat.HeartbeatLoop, "_emit", staticmethod(events.append))
    session, backend, launch = heartbeat.build_session(args)
    notes = [event.get("note", "").lower() for event in events if event.get("heartbeat") == "launch"]
    if explicit:
        assert (launch["context_limit"], launch["context_limit_source"]) == (64000, "explicit")
        assert any("ceiling" in note and "64000" in note for note in notes)
    else:
        assert (launch["context_limit"], launch["context_limit_source"]) == (None, "provider default")
        assert backend.policy == session.context_policy == ContextPolicy.none()
        assert launch["context_policy"] == ContextPolicy.none().as_dict()
        assert all("ceiling" not in note for note in notes)

    clock = {"type": "tool_use", "id": "clock1", "name": "clock", "input": {}}
    # The first prompt crosses 64k only after including both cache buckets.
    first = dict(input_tokens=20000, cache_read_input_tokens=30000,
                 cache_creation_input_tokens=15000, output_tokens=7)
    client = ScriptedClient(response([clock], stop="tool_use", usage=first),
                            response(usage=dict(input_tokens=91, output_tokens=5)))
    backend._client = client
    session.exchange("hello")
    before, after = [{tool["name"] for tool in req["tools"]} for req in client.requests]
    assert "read" in before
    assert ("read" in after) == (not explicit)
    assert "update_state" in after
    usage = last_record(log)["usage"]
    assert usage["peak_prompt_tokens"] == 65000
    assert "peak_prompt_tokens_turns_unreported" not in usage
    assert usage["input_tokens"] == 65091
    assert usage["output_tokens"] == 12
    assert usage["cache_read_input_tokens"] == 30000
    assert usage["cache_creation_input_tokens"] == 15000


@pytest.mark.parametrize("provider", ["openai", "anthropic-direct"])
@pytest.mark.parametrize("truncated", [False, True], ids=["complete", "truncated"])
@pytest.mark.parametrize("prompts,peak,missing", [
    ([11, 53, 17], 53, 0),
    ([None, 53, None], 53, 2),
    ([17, None, 53], 53, 1),
    ([None, None, None], None, 3),
    ([None, 0, None], 0, 2),
])
def test_recorded_peak(tmp_path, provider, truncated, prompts, peak, missing):
    script = []
    for index, prompt in enumerate(prompts):
        final = index == len(prompts) - 1
        identifier = f"clock{index}"
        if provider == "openai":
            turn = _turn(content="done") if final else _turn(tool_calls=[_tool_call("clock", {}, identifier)])
            if prompt is None:
                del turn["usage"]
            else:
                turn["usage"]["prompt_tokens"] = prompt
            if final and truncated:
                turn["choices"][0]["finish_reason"] = "length"
        else:
            blocks = None if final else [{"type": "tool_use", "id": identifier, "name": "clock", "input": {}}]
            stop = ("max_tokens" if truncated else "end_turn") if final else "tool_use"
            usage = None if prompt is None else {"input_tokens": prompt, "output_tokens": 10}
            turn = response(blocks, stop=stop, usage=usage)
        script.append(turn)

    if provider == "openai":
        backend = _backend(script)
    else:
        from hamutay.anthropic_direct import AnthropicDirectBackend

        backend = AnthropicDirectBackend(client=ScriptedClient(*script), wake_mode="natural")
    log = tmp_path / "session.jsonl"
    session = OpenTasteSession(model=MODEL, backend=backend, log_path=str(log),
                               experiment_label="replay", project_root=tmp_path, enable_tools=True)
    if truncated:
        with pytest.raises(TruncatedReply):
            session.exchange("hello")
    else:
        session.exchange("hello")
    usage = last_record(log)["usage"]
    assert usage["peak_prompt_tokens"] == peak
    if missing:
        assert usage["peak_prompt_tokens_turns_unreported"] == missing
    else:
        assert "peak_prompt_tokens_turns_unreported" not in usage
    assert usage["input_tokens"] == sum(p for p in prompts if p is not None)
    assert usage["output_tokens"] == 10 * (len(prompts) - missing)
