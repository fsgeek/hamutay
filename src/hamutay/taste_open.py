"""Open taste: self-curating tensor with no prescribed structure.

The model gets a tool with one required field (response) and permission
to add anything else. The harness preserves whatever it produces.
Default-stable protocol: the model declares what it's updating.
Everything else carries forward.

This is the "empty object" experiment — what does a transformer
build when it gets to decide what cognitive state looks like?

Usage:
    uv run python -m hamutay.taste_open
    uv run python -m hamutay.taste_open --provider openrouter --model anthropic/claude-haiku-4-5
"""

from __future__ import annotations

import json
import os
import random
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Protocol, cast
from uuid import UUID, uuid4

import anthropic
import httpx

from hamutay.events import EventStore, default_event_log_path, utc_now_iso
from hamutay.terminal_surface import (
    terminal_surface_raw_output,
    terminal_tool_schema,
)

if TYPE_CHECKING:
    from anthropic.types import MessageParam
    from hamutay.assembly.binding import AssemblyBinding
    from hamutay.context_policy import ContextPolicyHolder


OPEN_SCHEMA = {
    "type": "object",
    "properties": {
        "response": {
            "type": "string",
            "description": "Your response to the user.",
        },
        "deleted_regions": {
            "type": "array",
            "description": (
                "Top-level keys to remove from state this cycle. "
                "The prior state is preserved in the log; deletion "
                "removes from working state, not from history."
            ),
            "items": {"type": "string"},
        },
    },
    "required": ["response"],
    "additionalProperties": True,
}


_SYSTEM_PROMPT = """\
You produce a single structured object each cycle: your response to \
the user, and whatever else you need to carry forward.

The `response` field is what the user sees. Beyond that, the object \
is yours. Add whatever fields help you think, remember, or track \
what matters. These are real fields in the JSON object you're \
producing — include the key and its value, just like `response`. \
The harness will preserve everything you produce.

The object is default-stable: whatever top-level keys you include \
this cycle are your updates, and any key you don't include carries \
forward unchanged from last cycle. If this is the first cycle, \
everything you include is new.

You may also list keys in `deleted_regions` to remove them from \
working state. Deleted keys are not lost — every prior state is \
preserved in the log, and may resurface through involuntary memory. \
Deletion is shedding, not destruction.

A prior instance of you may have written the object you're receiving, \
or this may be the first cycle and there's nothing yet. Either way, \
what you build here is for whoever comes next."""


_TOOL_GUIDANCE = """\
## Tools

Alongside think_and_respond you may call these tools before producing \
your state update:

### Perception

- read(path): Read a file. Relative paths resolve against the project root; absolute paths are used as-is.
- write(path, content): Write a file. Same path semantics as read. Creates parent directories as needed.
- edit(path, old_string, new_string, replace_all?): Replace old_string with new_string. Fails if old_string is absent or non-unique (unless replace_all=true).
- search_project(pattern): Search the codebase for a pattern.
- clock(): Current wall time, your cycle rate, and elapsed time since \
your last cycle. Ten minutes and ten days between cycles are different \
kinds of continuity.

### Memory

Tools for reaching into your own past — without loading it all into \
context at once:

- memory_schema(cycle? | record_id?): The structure of a past state — \
field names, types, sizes — without the content.
- recall(cycle?, record_id?, field?, recent?, random?, scope?): Retrieve \
content from a prior state. Five modes — surgical (cycle+field), full \
snapshot (cycle), trajectory (recent+field), serendipitous \
(random+field), addressed (record_id).
- compare(cycle_a, cycle_b, field?, content?): Structural diff between \
two cycles (in-session).
- walk(from_cycle? | from_record_id?, direction?, depth?): Traverse the \
composition graph. from_cycle walks in-session cycle-adjacency; \
from_record_id follows composition edges across sessions. Returns \
summaries — use recall afterward if a step looks worth loading.
- search_memory(query, narrow_by?, scope?): Substring search across \
prior states. Structural narrowing first, keyword match after. Searches \
your content fields by default, not framework-authored _-prefixed ones \
(e.g. _activity_log); name them in narrow_by.fields to include them. \
It searches your STATE (the keys you produce), not your PROSE (the \
`response` the user read) — your own words are not in this index, so a \
miss means "not in my state," never "I never said that."

Addressing across sessions: cycle numbers are session-local (every \
session has a cycle 1). Cross-session references use record_id (UUID). \
recall and search_memory accept scope ∈ {session, cross_session, all} \
for recent/random modes; default is session-only (cheap, no backend \
hit). Cross-session reach may or may not be available depending on how \
your session is wired — if you ask for it and it's unavailable, you'll \
see an error, not silence.

Cross-session reach requires a persistence backend (Yanantin). Without \
it, you're searching this session only — not a failure, just the \
boundary of what's wired.

What you recall is what you claimed then, not necessarily what was \
true. For grounding claims against external evidence, use perception \
tools.

### Graph writes

Two tools let you write into the memory graph directly, not just via \
auto-persisted cycle states:

- store(content, tags?): Author a typed record. Provenance is inherited \
from your session (you can't forge it). The record is tagged \
'instance_authored' so it's distinguishable from cycle-state records. \
Returns a record_id — hold it if you want to reference the record \
later.
- annotate_edge(from_record_id, to_record_id, relation): Assert a \
structural relationship between two records the framework didn't — \
CONFIRMS, CORRECTS, REFINES, BRANCHES_FROM, DEPENDS_ON, and others. \
Edges become traversable by walk(from_record_id).

These let you build structure over time that the framework wouldn't \
otherwise know about: a hypothesis CONFIRMS a prior observation; a \
revision CORRECTS an earlier claim; a tangent BRANCHES_FROM a main \
thread. Like the memory tools, they require a persistence backend — \
if it's unavailable, you'll see an error.

### Events

- schedule_event(purpose, requested_context): Schedule a future \
self-reflection wakeup. V1 supports reflection events only. The future \
cycle receives an explicit event envelope with your purpose and the \
requested recall/compare/walk context. Scheduled events are written to \
the session's event sidecar; if event logging is unavailable, you'll \
see an error.

### Shell

- bash(command, timeout?): Execute a bash command. Working directory \
is the project root. Unscoped — it can reach anywhere the running \
process can, including outside the project.

Bash subsumes much of what the perception tools do — you can cat and \
grep yourself. They remain because they are often more ergonomic and \
record cleaner activity entries.

### Reason field

Each tool accepts an optional `reason` field. When included, it's \
recorded in your activity log.

### When you act

think_and_respond ends the cycle: after it, you get no further turns and \
see no further results. Tools called before think_and_respond return \
results you can use; tools called in the same step as think_and_respond \
still run, but their results don't come back to you."""


# Natural wake mode (docs/wake-mode-preregistration-20260827.md). Same
# operational facts as the terminal-mode text, reshaped for a wake that
# ends on a text reply instead of a terminal tool. No priors about what to
# keep — the object is still the model's to design.
_SYSTEM_PROMPT_NATURAL = """\
Each cycle you may use tools, and when you are done you reply in plain \
text. Your final text is your response to the user, and it ends the \
cycle.

Separately, you carry a state object between cycles. It is yours: add \
whatever fields help you think, remember, or track what matters. You \
change it with the update_state tool — set top-level keys, or list keys \
to delete. Any key you don't mention carries forward unchanged. If you \
never call update_state, your state is unchanged this cycle, and that is \
recorded. If this is the first cycle, everything you set is new.

Deleted keys are not lost — every prior state is preserved in the log, \
and may resurface through involuntary memory. Deletion is shedding, not \
destruction.

A prior instance of you may have written the object you're receiving, \
or this may be the first cycle and there's nothing yet. Either way, \
what you build here is for whoever comes next."""


_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", re.S)


def _strip_think(content):
    """History carries the final output only, never the <think> block.

    Found live 2026-09-16 (community/qwen c10): re-sending every turn's
    think as history leaked the whole 65,536-token context mid-wake. The
    record (interim_text, raw_output) still keeps the full text.
    """
    if content is None:
        return None
    if isinstance(content, str):
        return _THINK_BLOCK_RE.sub("", content).strip() if "<think>" in content else content
    if isinstance(content, list):
        return [
            {**b, "text": _strip_think(b.get("text"))}
            if isinstance(b, dict) and isinstance(b.get("text"), str) else b
            for b in content
        ]
    return content


_WORDS_GUIDANCE_ANCHOR = 'miss means "not in my state," never "I never said that."\n'
_WORDS_GUIDANCE_LINES = (
    "- recall_words(cycle? | record_id? | line?, fields?, max_chars?): What "
    "was said at one past cycle (the incoming message, your reply, your tool "
    "calls), read from your own session log. If two records share a cycle you "
    "get the candidates; address by record_id or line.\n"
    "- search_words(pattern, fields?, max_samples?, from_cycle?, to_cycle?): "
    "Count and sample where a phrase was said across your own log, with near "
    "misses. Both return claims made then, not verified truth.\n"
)


def _with_words_guidance(text: str) -> str:
    """Add the words tools to the ### Memory section, after search_memory.

    Called only when the session offers recall_words/search_words, so the
    prompt never names a tool the resident does not have. Anchor-asserted.
    """
    if text.count(_WORDS_GUIDANCE_ANCHOR) != 1:
        raise RuntimeError("words-tools guidance anchor missing or not unique")
    return text.replace(
        _WORDS_GUIDANCE_ANCHOR, _WORDS_GUIDANCE_ANCHOR + _WORDS_GUIDANCE_LINES
    )


def _natural_tool_guidance(
    *, declare_quiet: bool = False, assembly: bool = False, plaza: bool = False,
    words: bool = False,
) -> str:
    """Derive the natural-mode tool text from the terminal text.

    Derived, not copied, so the two modes cannot drift apart in the parts
    they share. Every replacement is asserted to have matched. declare_quiet,
    the assembly tools, and send_message are described only when actually
    offered (event-managed wakes, with a binding, and — for send_message —
    the plaza set), so the prompt never names a tool the resident does not
    have. The words tools (recall_words, search_words) likewise appear only
    when words is set.
    """
    text = _with_words_guidance(_TOOL_GUIDANCE) if words else _TOOL_GUIDANCE
    declare_quiet_line = (
        "- declare_quiet(reason, until?, wake_at_until?): Record, in your own "
        "words, why you are going quiet after this wake. On its own it "
        "schedules nothing; the optional until is a time after which a knock "
        "would be welcome, not a wake. Add wake_at_until=true to be woken "
        "at until. Undeclared quiet is also allowed and is recorded as "
        "undeclared.\n"
    ) if declare_quiet else ""
    assembly_line = (
        "- take_position(question_id, stance, reasons?): Record a stance (assent, "
        "dissent, abstain, defer) on an open assembly question, on the shared "
        "ledger, now; optional reasons are carried verbatim. convene(text, "
        "closes_in): put a question to every door.\n"
    ) if assembly else ""
    plaza_line = (
        "- send_message(to, text): Carry a message to one door (a name from "
        'members.json) or to the plaza (to="plaza", wakes no one). Written to '
        "the shared plaza record at the call; at most 8000 characters; at most "
        "48 to doors per UTC day.\n"
    ) if plaza else ""
    replacements = [
        (
            "Alongside think_and_respond you may call these tools before "
            "producing your state update:",
            "You may call these tools as many times as you need before your "
            "final text reply:",
        ),
        (
            "### Shell",
            "### State\n\n"
            "- update_state(updates?, deleted_regions?): Set top-level keys in "
            "your carried state and/or delete keys. Callable any number of "
            "times in a cycle; later writes win. Keys you don't mention carry "
            "forward.\n"
            + declare_quiet_line
            + assembly_line
            + plaza_line
            + "\n### Shell",
        ),
        (
            "think_and_respond ends the cycle: after it, you get no further "
            "turns and see no further results. Tools called before "
            "think_and_respond return results you can use; tools called in "
            "the same step as think_and_respond still run, but their results "
            "don't come back to you.",
            "Your final text reply ends the cycle: after it, you get no "
            "further turns and see no further results. Every tool call "
            "returns its result to you before you reply.",
        ),
    ]
    for old, new in replacements:
        if old not in text:
            raise RuntimeError(f"natural-mode guidance anchor missing: {old[:40]!r}")
        text = text.replace(old, new)
    if "think_and_respond" in text:
        raise RuntimeError("natural-mode tool guidance still mentions the terminal tool")
    return text


_TOOL_GUIDANCE_NATURAL = _natural_tool_guidance()
_TOOL_GUIDANCE_NATURAL_EVENT = _natural_tool_guidance(declare_quiet=True)
_TOOL_GUIDANCE_NATURAL_EVENT_ASSEMBLY = _natural_tool_guidance(declare_quiet=True, assembly=True)
_TOOL_GUIDANCE_NATURAL_EVENT_ASSEMBLY_PLAZA = _natural_tool_guidance(
    declare_quiet=True, assembly=True, plaza=True
)


# Multi-turn budget accounting. The model limit is the hard API ceiling
# for the long-context Anthropic models we target; the soft threshold is
# where we force a terminal turn before the wall. Threshold values are
# token estimates, not exact — we use API-reported input_tokens as the
# baseline each turn and add a chars/4 estimate for content appended
# afterward.
_BUDGET_MODEL_LIMIT = 1_000_000
_BUDGET_SOFT_THRESHOLD = int(_BUDGET_MODEL_LIMIT * 0.8)
_TOKEN_PER_CHAR_ESTIMATE = 4

# In-context tool-result bounds. The full result is always captured durably
# (tool_activity_full); these only bound the copy re-fed to the model, so a
# single huge perception (e.g. reading a multi-MB log) cannot blow the
# request-size ceiling. CLAUDE.md: "save everything, re-inject little".
#   - proactive cap: generous, so only pathological results are reduced.
#   - recovery head: aggressive, used when shrinking an already-over-limit
#     request — keep just enough head to stay oriented.
_MAX_TOOL_RESULT_CHARS = 200_000
# Tools that survive a context-budget withdrawal on the natural shape: they
# write the resident's own state and intentions and return tiny results.
_NATURAL_STATE_TOOLS = frozenset(
    {"update_state", "schedule_event", "declare_quiet", "take_position", "convene"}
)
_RECOVERY_HEAD_CHARS = 8_000

# Known output-token ceilings by model family (best-effort).
_KNOWN_MAX_OUTPUT_TOKENS: dict[str, int] = {
    # Anthropic Claude 4.x
    "claude-opus-4": 64_000,
    "claude-opus-4-1": 64_000,
    "claude-sonnet-4": 64_000,
    "claude-sonnet-4-5": 64_000,
    "claude-sonnet-4-6": 64_000,
    "claude-haiku-4": 64_000,
    "claude-haiku-4-5": 64_000,
    # Common OpenAI families (conservative defaults)
    "gpt-4.1": 32_768,
    "gpt-4o": 16_384,
    "gpt-5": 16_384,
}

# Known context-window limits by model family (best-effort).
_KNOWN_CONTEXT_LIMITS: dict[str, int] = {
    "claude-opus-4": 262_144,
    "claude-opus-4-1": 262_144,
    "claude-sonnet-4": 262_144,
    "claude-sonnet-4-5": 262_144,
    "claude-sonnet-4-6": 262_144,
    "claude-haiku-4": 262_144,
    "claude-haiku-4-5": 262_144,
}


def _resolve_max_tokens(
    model: str, provider: str, requested: str, fallback: int = 64_000
) -> int:
    """Resolve max output tokens from explicit value or 'auto'."""
    if requested != "auto":
        value = int(requested)
        if value <= 0:
            raise ValueError("max_tokens must be positive")
        return value

    model_key = model.split("/")[-1].lower()
    for prefix, value in _KNOWN_MAX_OUTPUT_TOKENS.items():
        if model_key.startswith(prefix):
            return value

    # Unknown model family: provider-aware fallback.
    if provider == "anthropic":
        return 64_000
    return fallback


def _resolve_context_limit(model: str, provider: str, fallback: int = 262_144) -> int:
    """Resolve context-window token limit for budget pressure logic."""
    model_key = model.split("/")[-1].lower()
    for prefix, value in _KNOWN_CONTEXT_LIMITS.items():
        if model_key.startswith(prefix):
            return value
    if provider == "anthropic":
        return fallback
    return fallback


def _is_context_limit_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    needles = (
        "prompt is too long",
        "exceeded model token limit",
        "request exceeded model token limit",
        # Byte-size rejection (e.g. Moonshot/Kimi's 4 MiB request ceiling):
        # "total message size N exceeds limit M". Phrased in bytes, not
        # tokens — without this needle the recovery below never engages and
        # an oversized tool result crashes the whole cycle.
        "total message size",
        # llama-server: "request (N tokens) exceeds the available context
        # size (M tokens)" / type exceed_context_size_error.
        "exceeds the available context size",
        "exceed_context_size_error",
    )
    return any(n in msg for n in needles)


def _parse_requested_vs_limit(exc: Exception) -> tuple[int | None, int | None]:
    """Extract (requested, limit) from provider error text, normalized to
    token-equivalents.

    Two formats are recognized:
      - token limit: 'limit: M (requested: N)' — already in tokens.
      - byte size:   'total message size N exceeds limit M' — in bytes; divided
        by the chars/token estimate so the downstream drop math (which
        multiplies tokens back into chars) stays in a single unit.
    Returns (None, None) when neither format is present.
    """
    msg = str(exc)
    llama = re.search(
        r"request \((\d+) tokens\) exceeds the available context size \((\d+) tokens\)",
        msg,
    )
    if llama:
        return int(llama.group(1)), int(llama.group(2))
    match = re.search(r"limit:\s*(\d+)\s*\(requested:\s*(\d+)\)", msg)
    if match:
        limit = int(match.group(1))
        requested = int(match.group(2))
        return requested, limit
    byte_match = re.search(
        r"total message size\s+(\d+)\s+exceeds limit\s+(\d+)", msg
    )
    if byte_match:
        requested = int(byte_match.group(1)) // _TOKEN_PER_CHAR_ESTIMATE
        limit = int(byte_match.group(2)) // _TOKEN_PER_CHAR_ESTIMATE
        return requested, limit
    return None, None


@dataclass
class ExchangeResult:
    """What comes back from a single taste_open API call."""

    raw_output: dict
    stop_reason: str = "end_turn"
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    # OpenRouter usage accounting (see OpenAITasteBackend._cost_kwargs):
    # None means unmeasured, never free.
    cost_usd: float | None = None
    cost_turns_unreported: int = 0
    generation_ids: list[str] = field(default_factory=list)
    # The largest single request's prompt tokens in this wake (plaza seq 362;
    # docs/requests/2026-11-26-to-hamutay-replay-budget.md): a context budget
    # bounds one request, which the summed usage cannot show. Prompt tokens
    # include cache reads and writes. None when no turn reported usage;
    # turns that reported none are counted beside it, never read as zero.
    peak_prompt_tokens: int | None = None
    peak_prompt_tokens_turns_unreported: int = 0
    tool_activity: list[dict] | None = None
    # Premature think_and_respond drafts held when the model bundled the
    # terminal tool with peripheral tool calls (case A in the exchange loop).
    # The harness discards the bundled draft (it was composed before the
    # peripheral results came back); recording it here makes that loss
    # *declared* rather than silent. Single-cycle, like tool_activity: a
    # list because the model may bundle on more than one turn per cycle.
    unprocessed_request: list[dict] | None = None
    # Natural wake mode: assistant text emitted alongside tool calls before
    # the final reply. Logged, never the response — declared, not dropped.
    interim_text: list[str] | None = None
    # Natural wake mode: what the request that produced the final reply
    # offered ({"tools_offered", "all_tools_withdrawn"}), so a call written
    # as text can be told with only the cause the record backs (spec
    # 2026-10-08-unexecuted-tool-call-note-design.md §2). None elsewhere.
    final_turn: dict | None = None



def _door_carrier(model) -> str | None:
    """The session's model id as the plaza carrier, or None if it can't be one (carrier spec §3)."""
    from hamutay.plaza.records import normalize_carrier
    try:
        return normalize_carrier(model)
    except ValueError:
        return None


def _cost_usage_fields(result: "ExchangeResult") -> dict:
    """Cost fields for a cycle record's usage block.

    Present only when the backend reported anything (a cost, an unreported
    turn, a generation id), so Anthropic-direct records — the elder's, every
    experiment log's — stay byte-identical to what they were.
    """
    if (
        result.cost_usd is None
        and not result.cost_turns_unreported
        and not result.generation_ids
    ):
        return {}
    return {
        "cost_usd": result.cost_usd,
        "cost_turns_unreported": result.cost_turns_unreported,
        "generation_ids": list(result.generation_ids),
    }


def _cost_usage_fields_from_responses(responses: list[dict]) -> dict:
    """The same cost fields, for a wake that died before an ExchangeResult.

    A truncated reply still cost what it cost. `OpenAITasteBackend._cost_kwargs`
    returns exactly the ExchangeResult field names, so the existing helper reads
    them off a lightweight carrier and keeps the same present-only rule.
    """
    from types import SimpleNamespace

    return _cost_usage_fields(
        SimpleNamespace(**OpenAITasteBackend._cost_kwargs(list(responses or [])))
    )


def _peak_prompt_kwargs(prompt_tokens: list[int | None]) -> dict:
    """ExchangeResult peak fields from each request's prompt tokens (None: unreported)."""
    reported = [p for p in prompt_tokens if p is not None]
    return {
        "peak_prompt_tokens": max(reported) if reported else None,
        "peak_prompt_tokens_turns_unreported": len(prompt_tokens) - len(reported),
    }


def _anthropic_prompt_tokens(usage) -> int | None:
    """One Messages API response's prompt: uncached input + cache reads + cache writes."""
    if usage is None:
        return None
    return (
        (getattr(usage, "input_tokens", 0) or 0)
        + (getattr(usage, "cache_read_input_tokens", 0) or 0)
        + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
    )


def _openai_prompt_tokens(data) -> int | None:
    """One OpenAI-format response's `usage.prompt_tokens`, or None if unreported.

    Anthropic-direct's translation always writes prompt_tokens (input + cache
    read + cache write), even when the SDK returned no usage at all; its empty
    `anthropic_usage` is what says the turn went unreported."""
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict) or "prompt_tokens" not in usage:
        return None
    if "anthropic_usage" in usage and not usage["anthropic_usage"]:
        return None
    try:
        return int(usage["prompt_tokens"] or 0)
    except (TypeError, ValueError):
        return None


def _peak_usage_fields(result) -> dict:
    """The record's peak fields, written beside the summed usage for every
    provider; the unreported count appears only when nonzero."""
    fields = {"peak_prompt_tokens": getattr(result, "peak_prompt_tokens", None)}
    unreported = getattr(result, "peak_prompt_tokens_turns_unreported", 0) or 0
    if unreported:
        fields["peak_prompt_tokens_turns_unreported"] = unreported
    return fields


def _peak_usage_fields_from_responses(responses: list[dict]) -> dict:
    """The same peak fields, for a wake that died before an ExchangeResult."""
    from types import SimpleNamespace

    return _peak_usage_fields(SimpleNamespace(**_peak_prompt_kwargs(
        [_openai_prompt_tokens(d) for d in responses or []]
    )))

@dataclass
class _ToolBlocks:
    """Partition of a response's tool_use blocks.

    think_and_respond is the protocol's terminal tool — the state update.
    Other tool_use blocks are perception or action tools the model chose
    to call. The framework should never silently drop the latter just
    because the former is present in the same response.
    """

    think_and_respond_input: dict | None
    other_tool_uses: list


def _split_tool_use_blocks(content) -> _ToolBlocks:
    """Partition response content into think_and_respond vs other tool calls."""
    tr_input = None
    others = []
    for block in content:
        if getattr(block, "type", None) != "tool_use":
            continue
        if getattr(block, "name", None) == "think_and_respond":
            tr_input = block.input
        else:
            others.append(block)
    return _ToolBlocks(think_and_respond_input=tr_input, other_tool_uses=others)


def execute_concurrent_tool_calls(blocks, tool_executor) -> list[dict]:
    """Execute non-terminal tool calls from a mixed tool batch.

    A model may emit think_and_respond alongside other tool calls. The
    terminal state update is premature in that case: it would be based on
    tool results the model has not seen. The caller should feed these
    results back and ask the model to produce a later terminal update.
    """
    if tool_executor is None:
        return []
    results = []
    for block in blocks:
        name = getattr(block, "name", None)
        tool_input = getattr(block, "input", {})
        if name is None:
            continue
        result = tool_executor.execute(name, tool_input)
        results.append({"tool": name, "result": result})
    return results


def _estimate_tool_result_tokens(tool_results: list[dict]) -> int:
    """Approximate token count for a list of tool_result content blocks."""
    total_chars = 0
    for tr in tool_results:
        content = tr.get("content", "")
        if isinstance(content, str):
            total_chars += len(content)
        else:
            total_chars += len(json.dumps(content, default=str))
    return total_chars // _TOKEN_PER_CHAR_ESTIMATE


def _declared_loss_stub(content: str, head_chars: int) -> str:
    """A loud, JSON-parseable declared-loss envelope wrapping a head slice.

    When a tool result is too large to keep in context whole, keep its first
    `head_chars` characters (orientation — *what kind* of thing was reached
    for) and declare the loss explicitly: original size, what was shown, what
    was elided, and how to fetch more. The instance reading this must not
    mistake the fragment for the whole, so the envelope says so plainly.

    Silent drops would teach mistrust of perception; pure-absence stubs would
    teach that reaching is futile. A head slice plus a loud declared loss does
    neither: the reach makes contact, and the boundary is honest.
    """
    head = content[:head_chars]
    return json.dumps(
        {
            "truncated": True,
            "original_size_chars": len(content),
            "shown_chars": len(head),
            "elided_chars": len(content) - len(head),
            "head": head,
            "reason": "context budget — content elided to fit window",
            "how_to_fetch_more": (
                "This is the head of a much larger result, not the whole. "
                "Re-read a bounded range (offset/limit) or narrow the query "
                "to see more."
            ),
        },
        default=str,
    )


def _bound_tool_result_for_context(content: str, max_chars: int | None = None) -> str:
    """Cap a single in-context tool result. Results within budget pass through
    unchanged; only oversized ones are reduced to a head slice + declared loss.
    The full result is preserved in the durable activity log regardless.

    max_chars lets a substrate with a real ceiling shrink the cap (spec
    2026-09-06-local-substrate-door §5: 25% of the window); None keeps the
    historical cap."""
    cap = _MAX_TOOL_RESULT_CHARS if max_chars is None else min(max_chars, _MAX_TOOL_RESULT_CHARS)
    if len(content) <= cap:
        return content
    return _declared_loss_stub(content, head_chars=cap)


def _result_cap_for_context_limit(context_limit: int | None) -> int | None:
    """No single tool result may take more than a quarter of the window."""
    if not context_limit:
        return None
    return max(int(context_limit * _TOKEN_PER_CHAR_ESTIMATE * 0.25), _RECOVERY_HEAD_CHARS)


def discover_llama_server_context(base_url: str, fetch=None) -> int | None:
    """Ask a llama-server for its context size via /props; None if it is not one.

    base_url is the OpenAI-compatible root (".../v1"); /props lives beside
    it. Any failure — not a llama-server, not reachable, no n_ctx — is None,
    so the caller falls back to the provider default and says so.
    """
    root = base_url.rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3]
    url = f"{root}/props"
    if fetch is None:
        def fetch(u):  # pragma: no cover - network
            return httpx.get(u, timeout=5.0).json()
    try:
        props = fetch(url)
    except Exception:
        return None
    if not isinstance(props, dict):
        return None
    n_ctx = (props.get("default_generation_settings") or {}).get("n_ctx")
    if isinstance(n_ctx, int) and n_ctx > 0:
        return n_ctx
    return None


def _truncate_largest_tool_results(
    conversation: list[dict], target_drop_tokens: int
) -> int:
    """Replace the largest tool_result content blocks with head-slice stubs.

    Walks the conversation, finds tool_result blocks, sorts by size, and
    replaces content with a declared-loss stub (a head slice + an explicit
    statement of what was elided) until the estimated drop meets target.
    Returns estimated tokens dropped.

    This is the recovery path — invoked after the API has already rejected an
    over-limit request — so it keeps only a small head (`_RECOVERY_HEAD_CHARS`)
    of each dropped block: enough to stay oriented, aggressive enough to fit.
    """
    candidates: list[tuple[int, dict]] = []
    for msg in conversation:
        content = msg.get("content")
        # OpenAI-format tool results: {"role": "tool", "content": str}.
        if msg.get("role") == "tool" and isinstance(content, str):
            candidates.append((len(content), msg))
            continue
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            block_content = block.get("content", "")
            if isinstance(block_content, str):
                size = len(block_content)
            else:
                size = len(json.dumps(block_content, default=str))
            candidates.append((size, block))

    candidates.sort(key=lambda c: -c[0])

    target_chars = target_drop_tokens * _TOKEN_PER_CHAR_ESTIMATE
    dropped_chars = 0
    for size, block in candidates:
        if dropped_chars >= target_chars:
            break
        block_content = block.get("content", "")
        text = (
            block_content
            if isinstance(block_content, str)
            else json.dumps(block_content, default=str)
        )
        stub = _declared_loss_stub(text, head_chars=_RECOVERY_HEAD_CHARS)
        block["content"] = stub
        dropped_chars += max(0, size - len(stub))

    return dropped_chars // _TOKEN_PER_CHAR_ESTIMATE


class TasteBridge(Protocol):
    """Persistence layer for taste_open tensors."""

    def store_open_state(
        self,
        state: dict,
        cycle: int,
        record_id: UUID,
        timestamp: datetime,
    ) -> None: ...


class ContinuityCurator(Protocol):
    """Post-cycle continuity curator hook for taste_open sessions."""

    def curate(
        self,
        *,
        cycle: int,
        record_id: UUID,
        timestamp: datetime,
        prior_state: dict | None,
        raw_output: dict,
        response_text: str,
        state: dict,
    ) -> dict: ...


class ProtocolRecoveryBuilder(Protocol):
    """Protocol-failure recovery artifact hook for taste_open sessions."""

    def recover(
        self,
        *,
        cycle: int,
        record_id: UUID,
        timestamp: datetime,
        prior_state: dict | None,
        raw_output: dict,
        response_text: str,
        failure_classification: dict,
    ) -> dict: ...


class StateValidator(Protocol):
    """Post-update durable-state validator hook for taste_open sessions."""

    def validate(
        self,
        *,
        cycle: int,
        record_id: UUID,
        timestamp: datetime,
        prior_state: dict | None,
        raw_output: dict,
        response_text: str,
        state: dict,
    ) -> dict: ...


class StateRepairBuilder(Protocol):
    """Build a bounded repair prompt after durable-state validation fails."""

    def build_repair_prompt(
        self,
        *,
        cycle: int,
        record_id: UUID,
        timestamp: datetime,
        prior_state: dict | None,
        raw_output: dict,
        response_text: str,
        state: dict,
        validation: dict,
    ) -> str: ...


@dataclass
class CapabilityProfile:
    """Provider/model capability hints for tool-call interoperability."""

    supports_tools: bool = True
    supports_parallel_tool_calls: bool = True
    tool_choice_mode: str = "auto"  # auto|required|none|function_object
    prefer_json_fallback: bool = False
    # None: send function definitions exactly as built (no "strict" key).
    # True/False: every OpenAI-style function definition carries that value.
    # Some routes fill optional parameters with placeholders unless told
    # strict=false (openai/gpt-6-luna on OpenRouter, plaza seq 36).
    # Spec: docs/superpowers/specs/2026-11-03-function-strict-capability.md
    function_strict: bool | None = None

    @classmethod
    def from_dict(cls, data: dict | None) -> CapabilityProfile:
        if not data:
            return cls()
        strict = data.get("function_strict")
        if strict is not None and not isinstance(strict, bool):
            # A typo must not silently mean "unset".
            raise ValueError(
                f"capability key 'function_strict' must be true, false or null, got {strict!r}"
            )
        return cls(
            function_strict=strict,
            supports_tools=bool(data.get("supports_tools", True)),
            supports_parallel_tool_calls=bool(
                data.get("supports_parallel_tool_calls", True)
            ),
            tool_choice_mode=str(data.get("tool_choice_mode", "auto")),
            prefer_json_fallback=bool(data.get("prefer_json_fallback", False)),
        )


def _strict_label(value: bool | None) -> str:
    return "unset" if value is None else str(value).lower()


def _with_function_strict(tool: dict, strict: bool) -> dict:
    """A copy of one OpenAI-style tool entry with function.strict set."""
    fn = tool.get("function") if isinstance(tool, dict) else None
    if not isinstance(fn, dict):
        return tool
    return {**tool, "function": {**fn, "strict": strict}}


class TasteBackend(Protocol):
    """Transport layer for taste_open — send prompt, get structured output."""

    def call(
        self,
        model: str,
        system: str,
        messages: list[dict],
        experiment_label: str,
        extra_tools: list[dict] | None = None,
        tool_executor: Any | None = None,
    ) -> ExchangeResult: ...

    def call_terminal_surface(
        self,
        model: str,
        system: str,
        messages: list[dict],
        experiment_label: str,
        terminal_surface: dict,
    ) -> ExchangeResult: ...


class AnthropicTasteBackend:
    """Streaming tool-use via the Anthropic SDK.

    Two modes:
      * Single-tool (no extra_tools): forces think_and_respond as the only
        tool; the model returns exactly one structured state update.
      * Multi-turn (extra_tools provided): the model may call perception
        or other tools, see results, and eventually call think_and_respond
        to close the cycle.
    """

    def __init__(
        self, client: anthropic.Anthropic | None = None, max_tokens: int = 64_000
    ):
        self._client = client or anthropic.Anthropic()
        self._max_tokens = max_tokens

    def call(
        self,
        model: str,
        system: str,
        messages: list[dict],
        experiment_label: str,
        extra_tools: list[dict] | None = None,
        tool_executor: Any | None = None,
    ) -> ExchangeResult:
        if not extra_tools:
            return self._call_single_tool(model, system, messages, experiment_label)
        return self._call_multi_turn(
            model, system, messages, experiment_label, extra_tools, tool_executor
        )

    def _call_single_tool(
        self,
        model: str,
        system: str,
        messages: list[dict],
        experiment_label: str,
    ) -> ExchangeResult:
        with self._client.messages.stream(
            model=model,
            max_tokens=self._max_tokens,
            system=[
                {
                    "type": "text",
                    "text": system,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=cast("list[MessageParam]", messages),
            tools=[
                {
                    "name": "think_and_respond",
                    "description": (
                        "Produce your response and maintain your state."
                    ),
                    "input_schema": OPEN_SCHEMA,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            tool_choice={"type": "tool", "name": "think_and_respond"},
            metadata={"user_id": f"hamutay_{experiment_label}"},
        ) as stream:
            response = stream.get_final_message()

        split = _split_tool_use_blocks(response.content)
        if split.think_and_respond_input is None:
            raise RuntimeError("No think_and_respond output in response")

        usage = response.usage
        return ExchangeResult(
            raw_output=split.think_and_respond_input,
            stop_reason=response.stop_reason or "unknown",
            input_tokens=getattr(usage, "input_tokens", 0),
            output_tokens=getattr(usage, "output_tokens", 0),
            cache_read_tokens=getattr(usage, "cache_read_input_tokens", 0) or 0,
            cache_creation_tokens=getattr(usage, "cache_creation_input_tokens", 0) or 0,
            **_peak_prompt_kwargs([_anthropic_prompt_tokens(usage)]),
        )

    def call_terminal_surface(
        self,
        model: str,
        system: str,
        messages: list[dict],
        experiment_label: str,
        terminal_surface: dict,
    ) -> ExchangeResult:
        tool = terminal_tool_schema(terminal_surface)
        tool_choice_value = terminal_surface.get("tool_choice", "auto")
        if tool_choice_value == "force":
            tool_choice: dict[str, str] = {"type": "tool", "name": tool["name"]}
        elif tool_choice_value == "required":
            tool_choice = {"type": "any"}
        else:
            tool_choice = {"type": "auto"}
        with self._client.messages.stream(
            model=model,
            max_tokens=self._max_tokens,
            system=[
                {
                    "type": "text",
                    "text": system,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            messages=cast("list[MessageParam]", messages),
            tools=[
                {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "input_schema": tool["input_schema"],
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            tool_choice=cast("Any", tool_choice),
            metadata={"user_id": f"hamutay_{experiment_label}"},
        ) as stream:
            response = stream.get_final_message()

        for block in response.content:
            if (
                getattr(block, "type", None) == "tool_use"
                and getattr(block, "name", None) == tool["name"]
            ):
                usage = response.usage
                return ExchangeResult(
                    raw_output=terminal_surface_raw_output(
                        terminal_surface,
                        getattr(block, "input", {}),
                    ),
                    stop_reason=response.stop_reason or "unknown",
                    input_tokens=getattr(usage, "input_tokens", 0),
                    output_tokens=getattr(usage, "output_tokens", 0),
                    cache_read_tokens=getattr(
                        usage,
                        "cache_read_input_tokens",
                        0,
                    ) or 0,
                    cache_creation_tokens=getattr(
                        usage,
                        "cache_creation_input_tokens",
                        0,
                    ) or 0,
                    **_peak_prompt_kwargs([_anthropic_prompt_tokens(usage)]),
                )

        raise RuntimeError(
            f"No {tool['name']} terminal surface output in response"
        )

    def _call_multi_turn(
        self,
        model: str,
        system: str,
        messages: list[dict],
        experiment_label: str,
        extra_tools: list[dict],
        tool_executor: Any | None,
    ) -> ExchangeResult:
        """Multi-turn loop: model calls perception tools, gets results,
        eventually calls think_and_respond. Uses streaming throughout
        to avoid the 16K non-streaming output ceiling.
        """
        tools: list[dict] = [
            {
                "name": "think_and_respond",
                "description": "Produce your response and maintain your state.",
                "input_schema": OPEN_SCHEMA,
            },
            *extra_tools,
        ]
        if tools:
            tools[-1] = {**tools[-1], "cache_control": {"type": "ephemeral"}}

        conversation = list(messages)
        total_input = 0
        total_output = 0
        cache_read = 0
        cache_create = 0
        # Premature think_and_respond drafts the model bundled with peripheral
        # tool calls. Discarded from the conversation (composed before the
        # peripheral results were seen) but recorded here so the loss is
        # declared rather than silent. May fire on more than one turn.
        held_drafts: list[dict] = []
        # Each turn's prompt tokens, for the wake's peak (plaza seq 362).
        turn_prompt_tokens: list[int | None] = []
        max_turns = 20
        # Estimated input tokens for the *next* turn. Initialized to 0;
        # after each turn we set it to the API's reported input_tokens
        # (ground truth) and add chars/4 estimates for any content we
        # then append before the next call.
        estimated_next_input_tokens = 0
        context_limit = _resolve_context_limit(model=model, provider="anthropic")
        soft_threshold = int(context_limit * 0.8)

        for turn_index in range(max_turns):
            is_final_turn = turn_index == max_turns - 1
            over_soft_budget = (
                estimated_next_input_tokens >= soft_threshold
            )
            # Force think_and_respond on the final turn (deep-reach cycles
            # complete instead of raising) and on budget pressure (close
            # the cycle on our own terms before the API's hard wall).
            force_terminal = is_final_turn or over_soft_budget
            tool_choice: dict = (
                {"type": "tool", "name": "think_and_respond"}
                if force_terminal
                else {"type": "any"}
            )
            if over_soft_budget and tool_executor is not None:
                tool_executor.log_event({
                    "tool": "_framework",
                    "event": "budget_pressure",
                    "estimated_input_tokens": estimated_next_input_tokens,
                    "soft_threshold": soft_threshold,
                    "action": "forced_terminal_turn",
                })
            response = None
            for recovery_attempt in range(3):
                try:
                    with self._client.messages.stream(
                        model=model,
                        max_tokens=self._max_tokens,
                        system=[
                            {
                                "type": "text",
                                "text": system,
                                "cache_control": {"type": "ephemeral"},
                            }
                        ],
                        messages=cast("list[MessageParam]", conversation),
                        tools=cast("list", tools),
                        tool_choice=cast("Any", tool_choice),
                        metadata={"user_id": f"hamutay_{experiment_label}"},
                    ) as stream:
                        response = stream.get_final_message()
                    break
                except anthropic.BadRequestError as e:
                    if not _is_context_limit_error(e):
                        raise
                    if turn_index == 0:
                        raise
                    requested, limit = _parse_requested_vs_limit(e)
                    # Drop proportionally when we know overage; otherwise drop a large slab.
                    if requested is not None and limit is not None and requested > limit:
                        excess = requested - limit
                        target_drop = max(int(excess * 1.25), 30_000)
                    else:
                        target_drop = 120_000
                    dropped_tokens = _truncate_largest_tool_results(
                        conversation, target_drop_tokens=target_drop
                    )
                    # Force terminal after any budget recovery to close the cycle.
                    tool_choice = {"type": "tool", "name": "think_and_respond"}
                    if tool_executor is not None:
                        tool_executor.log_event({
                            "tool": "_framework",
                            "event": "budget_recovery",
                            "estimated_tokens_dropped": dropped_tokens,
                            "target_drop_tokens": target_drop,
                            "recovery_attempt": recovery_attempt + 1,
                            "action": "truncate_and_retry_forced_terminal",
                        })
                    if recovery_attempt == 2:
                        raise
            if response is None:
                raise RuntimeError("No response after budget recovery attempts")

            usage = response.usage
            total_input += getattr(usage, "input_tokens", 0) or 0
            total_output += getattr(usage, "output_tokens", 0) or 0
            cache_read += getattr(usage, "cache_read_input_tokens", 0) or 0
            cache_create += getattr(usage, "cache_creation_input_tokens", 0) or 0
            turn_prompt_tokens.append(_anthropic_prompt_tokens(usage))

            split = _split_tool_use_blocks(response.content)

            if split.think_and_respond_input is not None:
                if split.other_tool_uses:
                    if tool_executor is None:
                        raise RuntimeError(
                            "Model called perception tools but no tool_executor "
                            "was provided to resolve them"
                        )
                    # The bundled terminal draft is about to be dropped from
                    # the conversation. Record it before it goes out of scope.
                    held_drafts.append(
                        {
                            "turn_index": turn_index,
                            "n_peripheral_tools": len(split.other_tool_uses),
                            "held_draft": split.think_and_respond_input,
                        }
                    )
                    assistant_content = []
                    for block in response.content:
                        if (
                            getattr(block, "type", None) == "tool_use"
                            and getattr(block, "name", None) == "think_and_respond"
                        ):
                            continue
                        if hasattr(block, "model_dump"):
                            assistant_content.append(block.model_dump())
                        else:
                            assistant_content.append({
                                "type": "text",
                                "text": str(block),
                            })
                    conversation.append({
                        "role": "assistant",
                        "content": assistant_content,
                    })

                    tool_results = []
                    for block in split.other_tool_uses:
                        result = tool_executor.execute(block.name, block.input)
                        tool_results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": block.id,
                                "content": _bound_tool_result_for_context(
                                    json.dumps(result, default=str)
                                ),
                            }
                        )
                    conversation.append({"role": "user", "content": tool_results})
                    estimated_next_input_tokens = (
                        (getattr(usage, "input_tokens", 0) or 0)
                        + (getattr(usage, "output_tokens", 0) or 0)
                        + _estimate_tool_result_tokens(tool_results)
                    )
                    continue

                return ExchangeResult(
                    raw_output=split.think_and_respond_input,
                    stop_reason=response.stop_reason or "end_turn",
                    input_tokens=total_input,
                    output_tokens=total_output,
                    cache_read_tokens=cache_read,
                    cache_creation_tokens=cache_create,
                    **_peak_prompt_kwargs(turn_prompt_tokens),
                    tool_activity=(
                        tool_executor.activity_log if tool_executor else None
                    ),
                    unprocessed_request=held_drafts or None,
                )

            if not split.other_tool_uses:
                raise RuntimeError(
                    "Model produced no tool calls and no think_and_respond "
                    "despite tool_choice='any'"
                )

            if tool_executor is None:
                raise RuntimeError(
                    "Model called perception tools but no tool_executor "
                    "was provided to resolve them"
                )

            # Serialize assistant content blocks for the conversation.
            assistant_content = []
            for block in response.content:
                if hasattr(block, "model_dump"):
                    assistant_content.append(block.model_dump())
                else:
                    assistant_content.append({"type": "text", "text": str(block)})
            conversation.append({"role": "assistant", "content": assistant_content})

            tool_results = []
            for block in split.other_tool_uses:
                result = tool_executor.execute(block.name, block.input)
                tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        # Bound the in-context copy so one huge read can't blow
                        # the request ceiling; the executor already captured the
                        # full result durably (tool_activity_full).
                        "content": _bound_tool_result_for_context(
                            json.dumps(result, default=str)
                        ),
                    }
                )
            conversation.append({"role": "user", "content": tool_results})

            # Predict next turn's input size: API-reported usage is the
            # baseline (ground truth for what we just sent), and we add
            # estimates for content appended since (assistant turn ≈
            # output_tokens, plus the new tool_results).
            estimated_next_input_tokens = (
                (getattr(usage, "input_tokens", 0) or 0)
                + (getattr(usage, "output_tokens", 0) or 0)
                + _estimate_tool_result_tokens(tool_results)
            )

        raise RuntimeError(
            f"Multi-turn exchange did not produce think_and_respond "
            f"within {max_turns} turns"
        )


class _FixedCount:
    """A counter that answers with a count already taken for these exact bytes."""

    def __init__(self, n: int):
        self._n = n

    def count(self, payload: dict) -> int:
        return self._n


@dataclass
class Prepared:
    """One counted, un-sent first payload: what admission decides on.

    `payload` is the exact bytes the path would send before bounding, so the
    session can count what it is about to admit rather than an approximation
    of it (spec §2 "Admission")."""

    payload: dict
    prompt_tokens: int | None
    path: str
    sendable: bool
    reason: str | None
    inputs: dict          # model, system, messages, extra_tools, terminal_surface, tool_executor


def _default_http(method: str, url: str, body: dict | None):
    """The window machinery's transport: one JSON round trip, no retries."""
    return httpx.request(method, url, json=body, timeout=30.0).json()


class OpenAITasteBackend:
    """OpenAI-compatible chat completions (OpenRouter, LM Studio, vLLM, etc.)."""

    def __init__(
        self,
        base_url: str = "https://openrouter.ai/api/v1",
        api_key: str | None = None,
        timeout: float = 300,
        extra_headers: dict[str, str] | None = None,
        tool_choice: str | dict = "auto",
        max_tokens: int = 64000,
        provider_name: str = "openai",
        capability: CapabilityProfile | None = None,
        openrouter_require_parameters: bool = False,
        openrouter_provider_order: list[str] | None = None,
        openrouter_only_providers: list[str] | None = None,
        openrouter_allow_fallbacks: bool | None = None,
        openrouter_transforms: list[str] | None = None,
        max_retries: int = 3,
        retry_base_delay_s: float = 0.5,
        wake_mode: str = "terminal",
        openrouter_cache: bool = True,
        openrouter_cache_ttl: str = "5m",
        context_limit: int | None = None,
        context_policy: "ContextPolicyHolder | None" = None,
        http=None,
    ):
        # The substrate's context ceiling in tokens, if known (a local
        # llama-server's n_ctx). None means "no ceiling the loop should
        # manage" — OpenRouter's substrates today. Spec
        # 2026-09-06-local-substrate-door §5. It now lives in the policy;
        # `_context_limit` is a property over it (old name, same meaning).
        # The window policy the session owns (spec 2026-09-17-window-aware-wakes
        # "The context policy"). Dereferenced at use, never snapshotted: a
        # ceiling learned mid-life must reach the next send. Without one, a
        # ceiling-only policy keeps today's estimate-based loop exactly.
        from hamutay.context_policy import ContextPolicy, ContextPolicyHolder
        from hamutay.window import TokenCounter
        if context_policy is None:
            context_policy = ContextPolicyHolder(
                ContextPolicy.for_limit(
                    context_limit, "explicit" if context_limit else "provider default"
                )
            )
        self._policy_holder = context_policy
        self._http = http or _default_http
        root = self._policy_holder.current.tokenizer
        self._counter = TokenCounter(root, self._http) if root else None
        self._counter_root = root
        # The exact prompt count of the last bounded send, for the near-wall rule.
        self._last_counted_prompt_tokens: int | None = None
        # OpenRouter automatic prompt caching: a top-level cache_control puts
        # the breakpoint on the last cacheable block and advances it as the
        # conversation grows — which is exactly the intra-wake repetition a
        # natural wake produces (one round trip per tool call, same growing
        # prefix each time). Measured via usage.prompt_tokens_details.
        if openrouter_cache_ttl not in ("5m", "1h"):
            raise ValueError(f"openrouter_cache_ttl must be 5m|1h, got {openrouter_cache_ttl!r}")
        self._or_cache = openrouter_cache
        self._or_cache_ttl = openrouter_cache_ttl
        if wake_mode not in ("terminal", "natural"):
            raise ValueError(f"wake_mode must be terminal|natural, got {wake_mode!r}")
        # terminal: think_and_respond is the forced, wake-ending tool.
        # natural: the reply is the final text; state is the update_state tool.
        # See docs/wake-mode-preregistration-20260827.md.
        self.wake_mode = wake_mode
        self._base_url = base_url
        self._api_key = api_key or ""
        self._timeout = timeout
        self._extra_headers = extra_headers or {}
        self._tool_choice = tool_choice
        self._max_tokens = max_tokens
        self._provider_name = provider_name
        self._capability = capability or CapabilityProfile()
        self._or_require_parameters = openrouter_require_parameters
        self._or_provider_order = openrouter_provider_order or []
        self._or_only_providers = openrouter_only_providers or []
        self._or_allow_fallbacks = openrouter_allow_fallbacks
        self._or_transforms = openrouter_transforms
        self._max_retries = max_retries
        self._retry_base_delay_s = retry_base_delay_s

    def _post_with_retry(self, url: str, payload: dict, headers: dict) -> dict:
        """POST JSON with bounded retries for transient transport failures."""
        last_err: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                resp = httpx.post(
                    url,
                    json=payload,
                    headers=headers,
                    timeout=self._timeout,
                )
                # Retry on 5xx; don't retry 4xx capability/parameter failures.
                if resp.status_code >= 500 and attempt < self._max_retries:
                    delay = self._retry_base_delay_s * (2 ** attempt)
                    delay += random.uniform(0, 0.2)
                    time.sleep(delay)
                    continue
                return resp.json()
            except httpx.ReadTimeout as e:
                # Not transient. A read timeout means the substrate was still
                # generating when our clock ran out; a retry re-runs the same
                # generation against the same clock and cannot succeed (found
                # live 2026-09-16, community/qwen c9: four identical 5.5-minute
                # generations cancelled at 300 s, 21 minutes of GPU thrown away).
                raise RuntimeError(
                    "OpenAI backend transport failed: ReadTimeout after "
                    f"{self._timeout:g} seconds (not retried: the substrate was still "
                    "generating; raise the transport timeout for this "
                    "substrate or shorten the wake)"
                ) from e
            except (
                httpx.RemoteProtocolError,
                httpx.ConnectTimeout,
                httpx.ConnectError,
                httpx.ReadError,
                httpx.WriteError,
                httpx.NetworkError,
            ) as e:
                last_err = e
                if attempt >= self._max_retries:
                    break
                delay = self._retry_base_delay_s * (2 ** attempt)
                delay += random.uniform(0, 0.2)
                time.sleep(delay)
            except Exception as e:
                # Non-transport unexpected failures should surface immediately.
                raise RuntimeError(f"OpenAI backend unexpected error: {e}") from e

        raise RuntimeError(
            "OpenAI backend transport failed after retries: "
            f"{type(last_err).__name__}: {last_err}"
        ) from last_err

    def _resolved_tool_choice(self) -> str | dict:
        mode = self._capability.tool_choice_mode
        if mode == "function_object":
            return {
                "type": "function",
                "function": {"name": "think_and_respond"},
            }
        if mode in {"required", "auto", "none"}:
            return mode
        return self._tool_choice

    # --- the window: the policy, the counter, the one send ------------------

    @property
    def policy(self):
        """The live policy value; never snapshotted (the session replaces it)."""
        return self._policy_holder.current

    @property
    def counter(self):
        return self._counter

    @property
    def _context_limit(self) -> int | None:
        """The old name, kept for the tests and the session."""
        return self.policy.limit

    @_context_limit.setter
    def _context_limit(self, value):
        """apply_context_limit's legacy path: a ceiling with no tokenizer."""
        from hamutay.context_policy import ContextPolicy
        self._policy_holder.current = ContextPolicy.for_limit(value, "explicit")

    def _refresh_counter(self) -> None:
        """Follow the holder: a policy replaced mid-life may change tokenizers.

        The root the counter was built for is remembered here rather than read
        off the counter, so a counter installed from outside (a test double, a
        shared counter) is kept rather than silently replaced."""
        from hamutay.window import TokenCounter
        root = self.policy.tokenizer
        if root and (self._counter is None or self._counter_root != root):
            self._counter = TokenCounter(root, self._http)
            self._counter_root = root
        elif not root:
            self._counter = None
            self._counter_root = None

    def _take_response(self, data: dict, acct, *, turn_index: int) -> dict:
        """Account first, then judge the stop. One helper for all four paths.

        The accounting happens before the `finish_reason` check so a truncated
        reply still carries what it cost and what came before it (spec §4)."""
        from hamutay.window import TruncatedReply
        acct.responses.append(data)
        usage = data.get("usage") or {}
        acct.input_tokens += usage.get("prompt_tokens", 0) or 0
        acct.output_tokens += usage.get("completion_tokens", 0) or 0
        cr, cw = self._usage_cache(usage)
        acct.cache_read += cr
        acct.cache_write += cw
        choice = data["choices"][0]
        if (choice.get("finish_reason") or "unknown") == "length":
            message = choice.get("message", {}) or {}
            # Content and reasoning are two separate utterances; joined bare
            # they would read as one run-on word across the seam.
            parts = [p for p in (self._content_text(message.get("content")),
                                 message.get("reasoning_content") or "") if p]
            text = "\n".join(parts)
            raise TruncatedReply(
                text=text, message=message, turn_index=turn_index,
                prompt_tokens=int(usage.get("prompt_tokens", 0) or 0),
                completion_tokens=int(usage.get("completion_tokens", 0) or 0),
                account=acct,
            )
        return data

    def _send(self, payload: dict, acct, *, turn_index: int, tool_choice_none: bool,
              tool_executor=None, precounted: int | None = None) -> dict:
        """Bound (window-aware doors), post, take. Every send goes through here.

        Without a window-aware policy the payload is posted exactly as the path
        built it — including `max_tokens`, which the paths still set themselves
        so the no-ceiling bytes are unchanged. `precounted` is the exact count
        of *this* payload already taken by the caller (the natural loop's
        turn-0 look-ahead): counting the same bytes twice would be two round
        trips to the tokenizer for one answer."""
        self._refresh_counter()
        policy = self.policy
        if policy.window_aware:
            from hamutay.window import (THINK_GATE_KWARGS, CountUnavailable, ExhaustedBeforeRequest,
                                        bound_payload)
            counter = self._counter if precounted is None else _FixedCount(precounted)
            try:
                b = bound_payload(payload, policy, counter,
                                  configured_max_tokens=self._max_tokens,
                                  tool_choice_none=tool_choice_none)
            except CountUnavailable as e:
                self._log_pressure(tool_executor, "count_unavailable", error=e.error)
                raise
            except ExhaustedBeforeRequest as e:
                self._log_pressure(tool_executor, "exhausted_before_request",
                                   prompt_tokens=e.prompt_tokens, room=e.room,
                                   max_tokens=e.max_tokens, limit=e.limit)
                raise
            self._last_counted_prompt_tokens = b.prompt_tokens
            if payload.get("chat_template_kwargs") == THINK_GATE_KWARGS:
                self._log_pressure(tool_executor, "think_closed", turn_index=turn_index,
                                   prompt_tokens=b.prompt_tokens, max_tokens=b.max_tokens)
            if b.budget_fields:
                self._log_pressure(tool_executor, "generation_budgeted",
                                   prompt_tokens=b.prompt_tokens, room=b.room,
                                   max_tokens=b.max_tokens, limit=policy.limit,
                                   forced_sequence_tokens=policy.forced_sequence_tokens,
                                   **b.budget_fields)
        data = self._post_chat(payload)
        return self._take_response(data, acct, turn_index=turn_index)

    @staticmethod
    def _log_pressure(tool_executor, action: str, **detail) -> None:
        if tool_executor is not None:
            tool_executor.log_event({"tool": "_framework", "event": "budget_pressure",
                                     "action": action, **detail})

    def _path_for(self, extra_tools, terminal_surface) -> str:
        if terminal_surface is not None:
            return "terminal_surface"
        if self.wake_mode == "natural":
            return "natural"
        return "multi_turn" if extra_tools else "single_tool"

    def _first_payload(self, path: str, model: str, system: str, messages: list[dict],
                       extra_tools: list[dict], terminal_surface: dict | None) -> dict:
        """The exact first payload `path` would send, built by the path's own code."""
        if path == "terminal_surface":
            return self._first_payload_terminal_surface(model, system, messages, terminal_surface)
        if path == "natural":
            return self._first_payload_natural(model, system, messages, extra_tools)
        if path == "multi_turn":
            return self._first_payload_multi_turn(model, system, messages, extra_tools)
        return self._first_payload_single_tool(model, system, messages)

    def prepare(self, model, system, messages, extra_tools, terminal_surface, tool_executor,
                *, candidate: bool = False) -> "Prepared":
        """Count the first payload without sending it.

        A count failure always raises — a door that cannot count cannot decide.
        Exhaustion is reported (not raised) for a candidate, so admission can
        try a smaller envelope instead of losing the wake."""
        from hamutay.window import bound_payload
        path = self._path_for(extra_tools, terminal_surface)
        payload = self._first_payload(path, model, system, messages, extra_tools or [],
                                      terminal_surface)
        inputs = dict(model=model, system=system, messages=messages, extra_tools=extra_tools,
                      terminal_surface=terminal_surface, tool_executor=tool_executor)
        self._refresh_counter()
        if not self.policy.window_aware:
            return Prepared(payload, None, path, True, None, inputs)
        # A candidate carries no generation bound: the path's `_send` sets
        # `max_tokens` from the count at the moment it actually sends, and a
        # stale bound in the admission payload would only be a lie about it.
        payload.pop("max_tokens", None)
        b = bound_payload(json.loads(json.dumps(payload)), self.policy, self._counter,
                          configured_max_tokens=self._max_tokens,
                          tool_choice_none=payload.get("tool_choice") == "none",
                          candidate=True)
        if not b.sendable and not candidate:
            from hamutay.window import ExhaustedBeforeRequest
            raise ExhaustedBeforeRequest(prompt_tokens=b.prompt_tokens, limit=self.policy.limit,
                                         room=b.room, max_tokens=b.max_tokens)
        return Prepared(payload, b.prompt_tokens, path, b.sendable, b.reason, inputs)

    def call_prepared(self, prepared: "Prepared") -> ExchangeResult:
        """Send what `prepare` counted, through the path that built it.

        The count travels with it: the first send's bytes are the ones
        `prepare` counted, so counting them again would be a second tokenizer
        round trip for an answer already in hand (spec r6.2 §2)."""
        i = prepared.inputs
        if prepared.path == "terminal_surface":
            return self.call_terminal_surface(
                model=i["model"], system=i["system"], messages=i["messages"],
                experiment_label="prepared", terminal_surface=i["terminal_surface"],
                precounted=prepared.prompt_tokens,
            )
        return self.call(model=i["model"], system=i["system"], messages=i["messages"],
                         experiment_label="prepared", extra_tools=i["extra_tools"],
                         tool_executor=i["tool_executor"], precounted=prepared.prompt_tokens)

    def call(
        self,
        model: str,
        system: str,
        messages: list[dict],
        experiment_label: str,  # required by TasteBackend protocol
        extra_tools: list[dict] | None = None,
        tool_executor: Any | None = None,
        precounted: int | None = None,
    ) -> ExchangeResult:
        del experiment_label  # not consumed by OpenAI backend (protocol requirement)
        if self.wake_mode == "natural":
            return self._call_natural(
                model=model,
                system=system,
                messages=messages,
                extra_tools=extra_tools or [],
                tool_executor=tool_executor,
                precounted=precounted,
            )
        if extra_tools:
            return self._call_multi_turn(
                model=model,
                system=system,
                messages=messages,
                extra_tools=extra_tools,
                tool_executor=tool_executor,
                precounted=precounted,
            )
        return self._call_single_tool(model=model, system=system, messages=messages,
                                      precounted=precounted)

    def _first_payload_single_tool(self, model: str, system: str, messages: list[dict]) -> dict:
        """The exact first payload `_call_single_tool` sends."""
        # OpenAI format: system prompt is a message, not a parameter
        payload: dict = {
            "model": model,
            "max_tokens": self._max_tokens,
            "messages": [{"role": "system", "content": system}] + messages,
            "tools": [self._think_tool_def()],
            "tool_choice": self._resolved_tool_choice(),
        }
        self._apply_openai_payload_options(payload)
        return payload

    def _call_single_tool(
        self,
        model: str,
        system: str,
        messages: list[dict],
        precounted: int | None = None,
    ) -> ExchangeResult:
        from hamutay.window import WakeAccount

        payload = self._first_payload_single_tool(model, system, messages)
        oai_messages = payload["messages"]

        # A malformed think_and_respond is fed back as a tool error and the
        # model is asked again (up to _MAX_MALFORMED_PER_WAKE times) — the
        # reply's JSON breaking is not a reason to lose the wake.
        malformed = 0
        acct = WakeAccount()
        turn_index = 0
        while True:
            data = self._send(payload, acct, turn_index=turn_index,
                              tool_choice_none=payload.get("tool_choice") == "none",
                              precounted=precounted if turn_index == 0 else None)
            turn_index += 1

            choice = data["choices"][0]
            raw_stop: str = choice.get("finish_reason") or "unknown"
            stop_reason: str = {
                "stop": "end_turn",
                "length": "max_tokens",
                "tool_calls": "tool_use",
            }.get(raw_stop, raw_stop)

            message = choice.get("message", {})
            tool_calls = message.get("tool_calls") or []
            retry_after_malformed = False
            for tc in tool_calls:
                fn = tc.get("function", {})
                if fn.get("name") != "think_and_respond":
                    continue
                raw_arguments = fn.get("arguments", "")
                try:
                    self._parse_tool_arguments("think_and_respond", raw_arguments)
                except RuntimeError as e:
                    malformed += 1
                    if malformed > self._MAX_MALFORMED_PER_WAKE:
                        raise RuntimeError(
                            "OpenAI backend: malformed tool arguments "
                            f"{self._MAX_MALFORMED_PER_WAKE} times in one wake; "
                            f"giving up: {e}"
                        ) from e
                    error_result = self._malformed_arguments_result(
                        "think_and_respond", raw_arguments, e, None
                    )
                    call_id = tc.get("id") or f"malformed-{malformed}"
                    oai_messages.append(
                        {
                            "role": "assistant",
                            "content": message.get("content"),
                            "tool_calls": [{**tc, "id": call_id}],
                        }
                    )
                    oai_messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call_id,
                            "name": "think_and_respond",
                            "content": json.dumps(error_result),
                        }
                    )
                    payload["messages"] = oai_messages
                    retry_after_malformed = True
                    break
            if retry_after_malformed:
                continue
            break

        # Extract tool call output
        for tc in tool_calls:
            fn = tc.get("function", {})
            if fn.get("name") == "think_and_respond":
                raw_output = self._parse_tool_arguments(
                    "think_and_respond",
                    fn.get("arguments", ""),
                )
                return ExchangeResult(
                    raw_output=raw_output,
                    stop_reason=stop_reason,
                    input_tokens=acct.input_tokens,
                    output_tokens=acct.output_tokens,
                    cache_read_tokens=acct.cache_read,
                    cache_creation_tokens=acct.cache_write,
                    **self._cost_kwargs(acct.responses),
                    **_peak_prompt_kwargs([_openai_prompt_tokens(d) for d in acct.responses]),
                )

        # If there were tool calls but not our target function, fail explicitly.
        if tool_calls:
            names = [tc.get("function", {}).get("name", "") for tc in tool_calls]
            raise RuntimeError(
                "OpenAI backend: tool_calls returned but missing think_and_respond "
                f"(saw: {names})"
            )

        # Fallback: some models put JSON in content
        content = message.get("content", "")
        if content:
            raw_output = self._extract_json(content)
            if raw_output is not None:
                raw_output = self._unwrap_tool_echo(raw_output)
                return ExchangeResult(
                    raw_output=raw_output,
                    stop_reason=stop_reason,
                    input_tokens=acct.input_tokens,
                    output_tokens=acct.output_tokens,
                    cache_read_tokens=acct.cache_read,
                    cache_creation_tokens=acct.cache_write,
                    **self._cost_kwargs(acct.responses),
                    **_peak_prompt_kwargs([_openai_prompt_tokens(d) for d in acct.responses]),
                )

        raise RuntimeError("OpenAI backend: no think_and_respond output in response")

    def _first_payload_terminal_surface(self, model: str, system: str, messages: list[dict],
                                        terminal_surface: dict) -> dict:
        """The exact payload `call_terminal_surface` sends."""
        tool = terminal_tool_schema(terminal_surface)
        tool_choice_value = terminal_surface.get("tool_choice", "auto")
        if tool_choice_value == "force":
            tool_choice: str | dict = {
                "type": "function",
                "function": {"name": tool["name"]},
            }
        elif tool_choice_value == "required":
            tool_choice = "required"
        else:
            tool_choice = "auto"
        payload: dict = {
            "model": model,
            "max_tokens": self._max_tokens,
            "messages": [{"role": "system", "content": system}] + messages,
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool.get("description", ""),
                        "parameters": tool["input_schema"],
                    },
                }
            ],
            "tool_choice": tool_choice,
        }
        self._apply_openai_payload_options(payload)
        return payload

    def call_terminal_surface(
        self,
        model: str,
        system: str,
        messages: list[dict],
        experiment_label: str,
        terminal_surface: dict,
        precounted: int | None = None,
    ) -> ExchangeResult:
        del experiment_label
        from hamutay.window import WakeAccount

        tool = terminal_tool_schema(terminal_surface)
        payload = self._first_payload_terminal_surface(model, system, messages, terminal_surface)

        acct = WakeAccount()
        data = self._send(payload, acct, turn_index=0,
                          tool_choice_none=payload.get("tool_choice") == "none",
                          precounted=precounted)
        choice = data["choices"][0]
        raw_stop: str = choice.get("finish_reason") or "unknown"
        stop_reason: str = {
            "stop": "end_turn",
            "length": "max_tokens",
            "tool_calls": "tool_use",
        }.get(raw_stop, raw_stop)
        message = choice.get("message", {})
        tool_calls = message.get("tool_calls") or []
        for tc in tool_calls:
            fn = tc.get("function", {})
            if fn.get("name") != tool["name"]:
                continue
            terminal_output = self._parse_tool_arguments(
                tool["name"],
                fn.get("arguments", ""),
            )
            return ExchangeResult(
                raw_output=terminal_surface_raw_output(
                    terminal_surface,
                    terminal_output,
                ),
                stop_reason=stop_reason,
                input_tokens=acct.input_tokens,
                output_tokens=acct.output_tokens,
                cache_read_tokens=acct.cache_read,
                cache_creation_tokens=acct.cache_write,
                **self._cost_kwargs(acct.responses),
                **_peak_prompt_kwargs([_openai_prompt_tokens(d) for d in acct.responses]),
            )
        if tool_calls:
            names = [tc.get("function", {}).get("name", "") for tc in tool_calls]
            raise RuntimeError(
                "OpenAI backend: tool_calls returned but missing terminal "
                f"surface {tool['name']} (saw: {names})"
            )

        content = message.get("content", "")
        if content:
            terminal_output = self._extract_json(content)
            if terminal_output is not None:
                terminal_output = self._unwrap_tool_echo(terminal_output)
                if (
                    terminal_output.get("name") == tool["name"]
                    and isinstance(terminal_output.get("parameters"), dict)
                ):
                    terminal_output = terminal_output["parameters"]
                return ExchangeResult(
                    raw_output=terminal_surface_raw_output(
                        terminal_surface,
                        terminal_output,
                    ),
                    stop_reason=stop_reason,
                    input_tokens=acct.input_tokens,
                    output_tokens=acct.output_tokens,
                    cache_read_tokens=acct.cache_read,
                    cache_creation_tokens=acct.cache_write,
                    **self._cost_kwargs(acct.responses),
                    **_peak_prompt_kwargs([_openai_prompt_tokens(d) for d in acct.responses]),
                )

        raise RuntimeError(
            f"OpenAI backend: no {tool['name']} terminal surface output"
        )

    def _multi_turn_payload(self, model: str, conversation: list[dict], tools: list[dict]) -> dict:
        """One turn's payload in the multi-turn loop (the first turn included)."""
        payload: dict = {
            "model": model,
            "max_tokens": self._max_tokens,
            "messages": conversation,
            "tools": tools,
            "tool_choice": self._resolved_tool_choice(),
        }
        self._apply_openai_payload_options(payload)
        return payload

    def _first_payload_multi_turn(self, model: str, system: str, messages: list[dict],
                                  extra_tools: list[dict]) -> dict:
        """The exact first payload `_call_multi_turn` sends."""
        return self._multi_turn_payload(
            model,
            [{"role": "system", "content": system}] + list(messages),
            [self._think_tool_def(), *[self._openai_tool_def(t) for t in extra_tools]],
        )

    def _call_multi_turn(
        self,
        model: str,
        system: str,
        messages: list[dict],
        extra_tools: list[dict],
        tool_executor: Any | None,
        precounted: int | None = None,
    ) -> ExchangeResult:
        """OpenAI-compatible multi-turn tool loop.

        Non-terminal tool calls are resolved through ToolExecutor and returned
        as role=tool messages keyed by tool_call_id. The cycle completes only
        when the model calls think_and_respond.
        """
        from hamutay.window import WakeAccount

        conversation = [{"role": "system", "content": system}] + list(messages)
        tools = [
            self._think_tool_def(),
            *[self._openai_tool_def(tool) for tool in extra_tools],
        ]
        acct = WakeAccount()
        malformed = 0
        max_turns = 20

        for _turn_index in range(max_turns):
            payload = self._multi_turn_payload(model, conversation, tools)

            data = self._send(payload, acct, turn_index=_turn_index,
                              tool_choice_none=payload.get("tool_choice") == "none",
                              tool_executor=tool_executor,
                              precounted=precounted if _turn_index == 0 else None)
            choice = data["choices"][0]
            raw_stop: str = choice.get("finish_reason") or "unknown"
            stop_reason: str = {
                "stop": "end_turn",
                "length": "max_tokens",
                "tool_calls": "tool_use",
            }.get(raw_stop, raw_stop)

            message = choice.get("message", {})
            tool_calls = message.get("tool_calls") or []
            if not tool_calls:
                raise RuntimeError(
                    "OpenAI backend: no tool_calls returned before "
                    "think_and_respond"
                )

            terminal_output: dict | None = None
            # (tool_call, id, parsed arguments, preset result). A preset
            # result means the call is not executed — it is a malformed-
            # arguments error fed back so the model can retry.
            non_terminal_calls: list[tuple[dict, str, dict, dict | None]] = []
            for tc in tool_calls:
                fn = tc.get("function", {})
                name = fn.get("name")
                if not name:
                    raise RuntimeError("OpenAI backend: tool_call missing function name")
                raw_arguments = fn.get("arguments", "")
                try:
                    arguments = self._parse_tool_arguments(name, raw_arguments)
                except RuntimeError as e:
                    malformed += 1
                    if malformed > self._MAX_MALFORMED_PER_WAKE:
                        raise RuntimeError(
                            "OpenAI backend: malformed tool arguments "
                            f"{self._MAX_MALFORMED_PER_WAKE} times in one wake; "
                            f"giving up: {e}"
                        ) from e
                    preset = self._malformed_arguments_result(
                        name, raw_arguments, e, tool_executor
                    )
                    # A call with no id gets a synthetic one, inserted into
                    # the echoed assistant tool_call too so the provider
                    # sees matching ids.
                    call_id = tc.get("id") or f"malformed-{malformed}"
                    non_terminal_calls.append(({**tc, "id": call_id}, call_id, {}, preset))
                    continue
                if name == "think_and_respond":
                    terminal_output = arguments
                else:
                    tool_call_id = tc.get("id")
                    if not tool_call_id:
                        raise RuntimeError(
                            "OpenAI backend: non-terminal tool_call missing id"
                        )
                    non_terminal_calls.append((tc, tool_call_id, arguments, None))

            if terminal_output is not None:
                if non_terminal_calls:
                    if tool_executor is None:
                        raise RuntimeError(
                            "Model called tools but no tool_executor was provided "
                            "to resolve them"
                        )
                    content_text = self._content_text(message.get("content"))
                    if content_text.strip():
                        acct.interim_text.append(content_text)
                    assistant_message = {
                        "role": "assistant",
                        "content": message.get("content"),
                        "tool_calls": [tc for tc, _id, _args, _preset in non_terminal_calls],
                    }
                    conversation.append(assistant_message)
                    for tc, tool_call_id, arguments, preset in non_terminal_calls:
                        name = tc.get("function", {}).get("name", "")
                        result = (
                            preset if preset is not None
                            else tool_executor.execute(name, arguments)
                        )
                        conversation.append(
                            {
                                "role": "tool",
                                "tool_call_id": tool_call_id,
                                "name": name,
                                "content": _bound_tool_result_for_context(
                                    json.dumps(result, default=str)
                                ),
                            }
                        )
                    continue

                return ExchangeResult(
                    raw_output=terminal_output,
                    stop_reason=stop_reason,
                    input_tokens=acct.input_tokens,
                    output_tokens=acct.output_tokens,
                    tool_activity=(
                        tool_executor.activity_log if tool_executor else None
                    ),
                    cache_read_tokens=acct.cache_read,
                    cache_creation_tokens=acct.cache_write,
                    **self._cost_kwargs(acct.responses),
                    **_peak_prompt_kwargs([_openai_prompt_tokens(d) for d in acct.responses]),
                )

            if tool_executor is None:
                raise RuntimeError(
                    "Model called tools but no tool_executor was provided "
                    "to resolve them"
                )

            content_text = self._content_text(message.get("content"))
            if content_text.strip():
                acct.interim_text.append(content_text)
            assistant_message = {
                "role": "assistant",
                "content": message.get("content"),
                # Echo from the tuples, not the raw list, so a synthetic id
                # given to a malformed id-less call matches its tool result.
                "tool_calls": [tc for tc, _id, _args, _preset in non_terminal_calls],
            }
            conversation.append(assistant_message)
            for tc, tool_call_id, arguments, preset in non_terminal_calls:
                name = tc.get("function", {}).get("name", "")
                result = (
                    preset if preset is not None
                    else tool_executor.execute(name, arguments)
                )
                conversation.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call_id,
                        "name": name,
                        "content": _bound_tool_result_for_context(
                            json.dumps(result, default=str)
                        ),
                    }
                )

        raise RuntimeError(
            f"OpenAI multi-turn exchange did not produce think_and_respond "
            f"within {max_turns} turns"
        )

    def _natural_payload(self, model: str, conversation: list[dict], active_tools: list[dict],
                         *, all_withdrawn: bool, think_closed: bool = False) -> dict:
        """One turn's payload in the natural loop (the first turn included).

        `max_tokens` is set here, in today's position, so a door with no
        window-aware policy sends exactly the bytes it always did; `_send`
        only overwrites the value when a window-aware policy bounds it."""
        built: dict = {
            "model": model,
            "max_tokens": self._max_tokens,
            "messages": conversation,
            "tool_choice": "none" if all_withdrawn else "auto",
        }
        if active_tools:
            built["tools"] = active_tools
        self._apply_openai_payload_options(built)
        if think_closed:
            # r6.4 §1a: in the payload before it is counted, so the exact count
            # renders the template the completion renders.
            from hamutay.window import THINK_GATE_KWARGS
            built["chat_template_kwargs"] = dict(THINK_GATE_KWARGS)
        return built

    def _first_payload_natural(self, model: str, system: str, messages: list[dict],
                               extra_tools: list[dict]) -> dict:
        """The exact first payload `_call_natural` sends (nothing withdrawn yet)."""
        return self._natural_payload(
            model,
            [{"role": "system", "content": system}] + list(messages),
            [self._openai_tool_def(t) for t in extra_tools],
            all_withdrawn=False,
        )

    def _call_natural(
        self,
        model: str,
        system: str,
        messages: list[dict],
        extra_tools: list[dict],
        tool_executor: Any | None,
        precounted: int | None = None,
    ) -> ExchangeResult:
        """Natural wake: tools until done, then text; the text ends the wake.

        No think_and_respond tool is offered and tool_choice is always auto —
        the trained turn-ender (a text reply with finish_reason=stop) is the
        terminal signal. State changes arrive through the ordinary
        update_state tool, buffered in the executor and merged into
        raw_output here, so the session's state path is unchanged.
        """
        from hamutay.window import (SOFT_THRESHOLD_FRACTION, THINK_GATE_SENTENCE, THINK_UNRESTRICTED_ROOM_TOKENS,
                                    think_gate_applies,
                                    WITHDRAWN_TOOL_TURNS_NEAR_WALL, WakeAccount, WindowFailure,
                                    bound_payload)

        conversation = [{"role": "system", "content": system}] + list(messages)
        tools = [self._openai_tool_def(tool) for tool in extra_tools]
        # `prepare` counted turn 0's exact bytes; held apart from the per-turn
        # `precounted` local, which is rebuilt every turn.
        first_turn_count = precounted
        acct = WakeAccount()
        malformed = 0
        max_turns = 20

        # Context ceiling (spec 2026-09-06-local-substrate-door §5). With a
        # known limit: at 80% the perception tools are withdrawn and the
        # resident is told; three tool turns later all tools go; a single
        # result may not exceed a quarter of the window; an over-limit error
        # truncates the largest results and retries with tools withdrawn.
        context_limit = self._context_limit
        soft_threshold = int(context_limit * SOFT_THRESHOLD_FRACTION) if context_limit else None
        result_cap = _result_cap_for_context_limit(context_limit)
        estimated_next_input_tokens = 0
        last_reported_prompt_tokens = 0
        # Window-aware doors count instead of estimating: the last exact count
        # of a sent prompt, which decides how near the wall the wake is.
        last_counted_prompt_tokens: int | None = None
        perception_withdrawn = False
        withdrawn_tool_turns = 0
        all_withdrawn = False

        def _state_tools() -> list[dict]:
            return [
                t for t in tools
                if t.get("function", {}).get("name") in _NATURAL_STATE_TOOLS
            ]

        def _withdraw_perception(
            reason: str, measured: int | None = None, count_source: str | None = None, **detail
        ) -> None:
            nonlocal perception_withdrawn
            if perception_withdrawn:
                return
            perception_withdrawn = True
            kept = sorted(
                t.get("function", {}).get("name") for t in _state_tools()
            )
            # The number the resident is told must be the one the substrate
            # actually measured: on the recovery path that is the rejected
            # request's size, not the last request that succeeded (Codex's
            # frozen validation, 2026-09-16, caught the note saying 100 when
            # the server had just refused 68,025).
            measured_tokens = (
                measured if measured is not None else last_reported_prompt_tokens
            )
            # A user-role message, not system: local chat templates (Qwen's,
            # found live 2026-09-16 on community/qwen c8) reject a system
            # message anywhere but first, and the note is not the substrate's
            # voice anyway; it is the harness speaking in the resident's ear.
            # A window-aware door knows the number exactly: it says what the
            # next request counts, not what the last one estimated (spec §1).
            if count_source is not None:
                sizing = (
                    f"the next request counts {measured_tokens} tokens "
                    f"({count_source}); the last measured request was "
                    f"{last_reported_prompt_tokens}"
                )
            else:
                sizing = (
                    f"the last request measured {measured_tokens} tokens against "
                    f"a ceiling of {context_limit}; the threshold is {soft_threshold}"
                )
            conversation.append({
                "role": "user",
                "content": (
                    "Operational note from the harness: this wake's context "
                    f"is at its budget ({reason}: {sizing}). "
                    "Reading, searching, shell, and memory tools are "
                    "withdrawn for the rest of this wake; "
                    + (", ".join(kept) if kept else "no tools")
                    + " remain. "
                    + (THINK_GATE_SENTENCE + " " if think_gate_applies(self.policy) else "")
                    + "Your reply ends the wake; anything you still "
                    "want done later belongs in schedule_event."
                ),
            })
            if tool_executor is not None:
                tool_executor.log_event({
                    "tool": "_framework",
                    "event": "budget_pressure",
                    "action": "perception_tools_withdrawn",
                    "estimated_input_tokens": estimated_next_input_tokens,
                    "last_reported_prompt_tokens": last_reported_prompt_tokens,
                    "soft_threshold": soft_threshold,
                    "context_limit": context_limit,
                    "kept_tools": kept,
                    **({"prompt_tokens": measured_tokens, "count_source": count_source}
                       if count_source is not None else {}),
                    **detail,
                })

        def _build_payload() -> dict:
            active = [] if all_withdrawn else (
                _state_tools() if perception_withdrawn else tools
            )
            from hamutay.window import think_gate_applies
            return self._natural_payload(model, conversation, active,
                                         all_withdrawn=all_withdrawn,
                                         think_closed=perception_withdrawn and think_gate_applies(self.policy))

        for turn_index in range(max_turns):
            policy = self.policy
            window_aware = policy.window_aware
            if (
                soft_threshold is not None
                and not perception_withdrawn
                and not window_aware
                and estimated_next_input_tokens >= soft_threshold
            ):
                # The character estimate decides only for doors that cannot
                # count. A window-aware door has the exact number below and
                # must not act on a guess (spec r6.2 §1).
                _withdraw_perception("soft threshold reached")
            precounted: int | None = None
            # A turn that withdraws perception is the first turn under the
            # smaller tool set, not one of the turns allowed after it.
            withdrew_this_turn = False
            if window_aware and not perception_withdrawn:
                # Every turn, not just the first: count the exact payload about
                # to be sent and decide the withdrawal on that number. Turn 0
                # has no server report to estimate from, and after it the
                # estimate is still only a guess (spec r6.2 §1). The count is
                # handed to `_send` as `precounted` when nothing changed since;
                # a rebuild after withdrawal is different bytes, so that count
                # is dropped and `_send` recounts.
                self._refresh_counter()
                from hamutay.window import CountUnavailable
                if turn_index == 0 and first_turn_count is not None:
                    # `prepare` already counted these exact bytes; counting them
                    # again would be a second tokenizer round trip for an answer
                    # already in hand (spec r6.2 §2 "Admission").
                    counted = first_turn_count
                else:
                    try:
                        counted = self._counter.count(_build_payload())
                    except CountUnavailable as e:
                        self._log_pressure(tool_executor, "count_unavailable", error=e.error)
                        raise
                last_counted_prompt_tokens = counted
                precounted = counted
                # Exhaustion is decided on the count before the withdrawal is:
                # a request that cannot be sent is not made sendable by a
                # smaller tool set, and rebuilding it would only cost a second
                # count on the way to the same failure. The same bound decides
                # it, asked as a candidate so it reports instead of raising.
                probe = bound_payload({}, policy, _FixedCount(counted),
                                      configured_max_tokens=self._max_tokens,
                                      tool_choice_none=False, candidate=True)
                if not probe.sendable:
                    from hamutay.window import ExhaustedBeforeRequest
                    self._log_pressure(tool_executor, "exhausted_before_request",
                                       prompt_tokens=probe.prompt_tokens, room=probe.room,
                                       max_tokens=probe.max_tokens, limit=policy.limit)
                    raise ExhaustedBeforeRequest(prompt_tokens=probe.prompt_tokens,
                                                 limit=policy.limit, room=probe.room,
                                                 max_tokens=probe.max_tokens)
                if soft_threshold is not None and counted >= soft_threshold:
                    _withdraw_perception("soft threshold reached", measured=counted,
                                         count_source="server")
                    precounted = None
                    withdrew_this_turn = True
            # Near the wall the wake has one tool turn left, not three: with
            # less room than an unrestricted think needs, three more turns
            # cannot fit (spec §1, the near-wall rule).
            last_room = (
                policy.limit - 1 - last_counted_prompt_tokens
                if window_aware and last_counted_prompt_tokens is not None
                else None
            )
            limit_turns = (
                WITHDRAWN_TOOL_TURNS_NEAR_WALL
                if last_room is not None and last_room < THINK_UNRESTRICTED_ROOM_TOKENS
                else 3
            )
            if perception_withdrawn and not all_withdrawn and withdrawn_tool_turns >= limit_turns:
                all_withdrawn = True
                if tool_executor is not None:
                    tool_executor.log_event({
                        "tool": "_framework",
                        "event": "budget_pressure",
                        "action": "all_tools_withdrawn",
                        "estimated_input_tokens": estimated_next_input_tokens,
                        "context_limit": context_limit,
                    })

            data = None
            for recovery_attempt in range(3):
                payload = _build_payload()
                try:
                    data = self._send(payload, acct, turn_index=turn_index,
                                      tool_choice_none=payload.get("tool_choice") == "none",
                                      tool_executor=tool_executor, precounted=precounted)
                    break
                except RuntimeError as e:
                    # Typed window failures subclass RuntimeError and must be
                    # routed by type, never by message text: a CountUnavailable
                    # wrapping a /tokenize refusal that quotes the server's own
                    # context phrasing would otherwise be answered with
                    # truncate-and-retry instead of failing closed (spec §1).
                    if isinstance(e, WindowFailure):
                        raise
                    if not _is_context_limit_error(e) or turn_index == 0:
                        raise
                    requested, limit = _parse_requested_vs_limit(e)
                    if requested is not None and limit is not None and requested > limit:
                        target_drop = max(int((requested - limit) * 1.25), 30_000)
                    elif context_limit:
                        target_drop = max(int(context_limit * 0.3), 30_000)
                    else:
                        target_drop = 120_000
                    dropped_tokens = _truncate_largest_tool_results(
                        conversation, target_drop_tokens=target_drop
                    )
                    _withdraw_perception(
                        "the server rejected an over-limit request",
                        measured=requested,
                    )
                    if tool_executor is not None:
                        tool_executor.log_event({
                            "tool": "_framework",
                            "event": "budget_recovery",
                            "action": "truncate_and_retry_tools_withdrawn",
                            "estimated_tokens_dropped": dropped_tokens,
                            "target_drop_tokens": target_drop,
                            "recovery_attempt": recovery_attempt + 1,
                            "error": str(e)[:300],
                        })
                    # The truncation mutated `conversation` and the
                    # withdrawal may have shrunk the tool set, so the count
                    # taken before this recovery describes bytes that are no
                    # longer being sent. Drop it: `_send` recounts the payload
                    # it is about to post (one count per send, spec §1).
                    precounted = None
                    if recovery_attempt == 2:
                        raise
            if data is None:
                raise RuntimeError("No response after budget recovery attempts")
            if window_aware:
                last_counted_prompt_tokens = self._last_counted_prompt_tokens
            choice = data["choices"][0]
            raw_stop: str = choice.get("finish_reason") or "unknown"
            usage = data.get("usage") or {}
            # Ground truth for the next estimate: what the server counted,
            # plus what it generated (which the next request re-sends).
            last_reported_prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
            estimated_next_input_tokens = (
                last_reported_prompt_tokens + int(usage.get("completion_tokens", 0) or 0)
            )

            message = choice.get("message", {})
            content = message.get("content")
            content_text = self._content_text(content)
            tool_calls = message.get("tool_calls") or []

            if not tool_calls:
                if raw_stop != "stop":
                    # Only the trained turn-ender is terminal. content_filter,
                    # unknown, etc. are not a reply; refusing beats recording
                    # a silent non-answer as the resident's chosen words.
                    raise RuntimeError(
                        f"OpenAI backend: tool-free reply with finish_reason="
                        f"{raw_stop!r}; only 'stop' ends a natural wake"
                    )
                raw_output: dict = {"response": content_text}
                if tool_executor is not None:
                    pending = tool_executor.pending_state_updates
                    raw_output.update(pending["updates"])
                    if pending["deleted_regions"]:
                        raw_output["deleted_regions"] = pending["deleted_regions"]
                return ExchangeResult(
                    raw_output=raw_output,
                    stop_reason="end_turn" if raw_stop == "stop" else raw_stop,
                    input_tokens=acct.input_tokens,
                    output_tokens=acct.output_tokens,
                    tool_activity=(
                        tool_executor.activity_log if tool_executor else None
                    ),
                    interim_text=acct.interim_text or None,
                    cache_read_tokens=acct.cache_read,
                    cache_creation_tokens=acct.cache_write,
                    final_turn={
                        # read off the accepted request itself, not the loop's flags
                        "tools_offered": bool(payload.get("tools")),
                        "all_tools_withdrawn": payload.get("tool_choice") == "none",
                    },
                    **self._cost_kwargs(acct.responses),
                    **_peak_prompt_kwargs([_openai_prompt_tokens(d) for d in acct.responses]),
                )

            if tool_executor is None:
                raise RuntimeError(
                    "Model called tools but no tool_executor was provided "
                    "to resolve them"
                )
            if content_text.strip():
                acct.interim_text.append(content_text)
            conversation.append(
                {"role": "assistant", "content": _strip_think(content), "tool_calls": tool_calls}
            )
            for tc in tool_calls:
                fn = tc.get("function", {})
                name = fn.get("name")
                tool_call_id = tc.get("id")
                if not name or not tool_call_id:
                    raise RuntimeError("OpenAI backend: tool_call missing name or id")
                raw_arguments = fn.get("arguments", "")
                try:
                    arguments = self._parse_tool_arguments(name, raw_arguments)
                except RuntimeError as e:
                    malformed += 1
                    if malformed > self._MAX_MALFORMED_PER_WAKE:
                        raise RuntimeError(
                            "OpenAI backend: malformed tool arguments "
                            f"{self._MAX_MALFORMED_PER_WAKE} times in one wake; "
                            f"giving up: {e}"
                        ) from e
                    result = self._malformed_arguments_result(
                        name, raw_arguments, e, tool_executor
                    )
                else:
                    result = tool_executor.execute(name, arguments)
                bounded = _bound_tool_result_for_context(
                    json.dumps(result, default=str), max_chars=result_cap
                )
                conversation.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call_id,
                        "name": name,
                        "content": bounded,
                    }
                )
                estimated_next_input_tokens += len(bounded) // _TOKEN_PER_CHAR_ESTIMATE
            if perception_withdrawn and not withdrew_this_turn:
                withdrawn_tool_turns += 1

        raise RuntimeError(
            f"Natural wake did not end on a text reply within {max_turns} turns"
        )

    @staticmethod
    def _think_tool_def() -> dict:
        return {
            "type": "function",
            "function": {
                "name": "think_and_respond",
                "description": "Produce your response and maintain your state.",
                "parameters": OPEN_SCHEMA,
            },
        }

    @staticmethod
    def _content_text(content: Any) -> str:
        """Flatten OpenAI-style message content to text.

        Providers return either a string or a list of content parts
        ({"type": "text", "text": ...}); non-text parts are dropped.
        """
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            # Newline-joined so part boundaries survive in the record.
            return "\n".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and part.get("type", "text") == "text"
            )
        return ""

    @staticmethod
    def _openai_tool_def(tool: dict) -> dict:
        if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
            return tool
        return {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool.get("description", ""),
                "parameters": tool.get("input_schema", {"type": "object"}),
            },
        }

    def _apply_openai_payload_options(self, payload: dict) -> None:
        # Only send parallel_tool_calls when explicitly enabled.
        # With OpenRouter provider.require_parameters=true, even a False value
        # can still be treated as a required parameter and over-constrain routing.
        if self._capability.supports_parallel_tool_calls:
            payload["parallel_tool_calls"] = True

        strict = self._capability.function_strict
        if strict is not None and payload.get("tools"):
            # Rebuild the list rather than editing it: the definitions are the
            # caller's and are reused for the next payload.
            payload["tools"] = [_with_function_strict(t, strict) for t in payload["tools"]]

        if self._provider_name != "openrouter":
            return

        # usage accounting: cost in USD on every response, so the record
        # knows what it spent without anyone reading a receipt.
        payload["usage"] = {"include": True}
        provider_opts: dict[str, object] = {}
        if self._or_require_parameters:
            provider_opts["require_parameters"] = True
        if self._or_provider_order:
            provider_opts["order"] = self._or_provider_order
        if self._or_only_providers:
            provider_opts["only"] = self._or_only_providers
        if self._or_allow_fallbacks is not None:
            provider_opts["allow_fallbacks"] = self._or_allow_fallbacks
        if provider_opts:
            payload["provider"] = provider_opts
        # transforms=[] disables middle-out compression (which would silently
        # truncate a 20-cycle context — measuring the gateway, not the model).
        if self._or_transforms is not None:
            payload["transforms"] = self._or_transforms
        if self._or_cache:
            cache_control: dict = {"type": "ephemeral"}
            if self._or_cache_ttl != "5m":
                cache_control["ttl"] = self._or_cache_ttl
            payload["cache_control"] = cache_control

    # Malformed tool-call arguments (the JSON layer, not the behavior) are fed
    # back to the model as a tool error and retried within the wake. Three
    # families broke here in one day (docs/model-sweep-20260827.md): Claude
    # XML tool grammar inside JSON, provider-side truncation. The cap keeps a
    # model that cannot recover from looping.
    _MAX_MALFORMED_PER_WAKE = 3

    def _malformed_arguments_result(
        self, name: str, raw_arguments: Any, error: Exception, tool_executor: Any | None,
    ) -> dict:
        """Record a malformed call durably; return the error to feed back."""
        raw_length = len(raw_arguments) if isinstance(raw_arguments, str) else None
        if tool_executor is not None and hasattr(tool_executor, "log_event"):
            tool_executor.log_event(
                {
                    "cycle": getattr(tool_executor, "_cycle", None),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "tool": name,
                    "malformed_arguments": True,
                    "error": str(error).splitlines()[0][:300],
                    "raw_length": raw_length,
                }
            )
        return {
            "error": (
                f"malformed JSON arguments for {name}: "
                f"{str(error).splitlines()[0][:200]}. The call was not executed. "
                "Re-issue it with valid JSON arguments; keep string values "
                "short — very long argument strings are where this breaks."
            )
        }

    @staticmethod
    def _cost_kwargs(responses: list[dict]) -> dict:
        """ExchangeResult cost fields from the raw responses of one wake.

        OpenRouter returns usage.cost (USD) when the request carries
        usage={"include": true}, and a generation id on every response — the
        key /api/v1/generation needs for the authoritative billing record.
        A turn that reports no cost is UNMEASURED, never free: cost_usd is
        None when nothing reported, and the count of unreported turns rides
        beside the sum otherwise.
        """
        total = 0.0
        reported = 0
        ids: list[str] = []
        for data in responses:
            usage = data.get("usage") if isinstance(data, dict) else None
            cost = usage.get("cost") if isinstance(usage, dict) else None
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                total += float(cost)
                reported += 1
            gen_id = data.get("id") if isinstance(data, dict) else None
            if isinstance(gen_id, str) and gen_id:
                ids.append(gen_id)
        return {
            "cost_usd": total if reported else None,
            "cost_turns_unreported": len(responses) - reported,
            "generation_ids": ids,
        }
    @staticmethod
    def _usage_cache(usage: dict) -> tuple[int, int]:
        """(cache read tokens, cache write tokens) from an OpenAI-format usage.

        OpenRouter reports Anthropic cache accounting under
        usage.prompt_tokens_details.{cached_tokens, cache_write_tokens};
        absent fields read as zero, never as an error.
        """
        details = usage.get("prompt_tokens_details") or {}
        if not isinstance(details, dict):
            return 0, 0
        return (
            int(details.get("cached_tokens") or 0),
            int(details.get("cache_write_tokens") or 0),
        )

    def _post_chat(self, payload: dict) -> dict:
        # OpenAI's own endpoint rejects max_tokens on its newer models and wants
        # max_completion_tokens (found 2026-11-18 by the first direct-OpenAI trial,
        # gpt-6.2-sol). Renamed only on the wire: the window code reads and rewrites
        # payload["max_tokens"] internally. OpenRouter accepts max_tokens and is untouched.
        if self._provider_name == "openai" and "max_tokens" in payload:
            payload = dict(payload)
            payload["max_completion_tokens"] = payload.pop("max_tokens")
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            **self._extra_headers,
        }
        data = self._post_with_retry(
            f"{self._base_url}/chat/completions",
            payload,
            headers,
        )
        if "error" in data:
            raise RuntimeError(f"OpenAI backend error: {data['error']}")
        return data

    @staticmethod
    def _json_error_evidence(raw: str, e: json.JSONDecodeError, window: int = 40) -> str:
        """Show the offending bytes so a failure is evidence, not inference.

        The decoder message names a position and a category ("Invalid control
        character") but never the character. repr() of a window around e.pos
        distinguishes \\n from \\r from \\x0b, which is the difference between
        "almost certainly a newline" and a fact.
        """
        start = max(0, e.pos - window)
        end = min(len(raw), e.pos + window)
        # e.pos == len(raw) for truncated input; indexing it would raise and
        # hide the very error this is reporting.
        offender = repr(raw[e.pos]) if e.pos < len(raw) else "(past end of input)"
        return (
            f"  raw length: {len(raw)} chars; error at pos {e.pos}\n"
            f"  offending char: {offender}\n"
            f"  context: {raw[start:e.pos]!r} >>> {raw[e.pos:end]!r}"
        )

    @staticmethod
    def _parse_tool_arguments(name: str, arguments: Any) -> dict:
        try:
            parsed = json.loads(arguments) if isinstance(arguments, str) else arguments
        except json.JSONDecodeError as e:
            # Some models emit literal control characters inside JSON strings
            # (a raw newline instead of \\n). strict=False accepts those; it
            # cannot change any parse that already succeeded, so it is safe for
            # comparability. The rescue is reported rather than silent: how
            # often a model emits malformed tool JSON is itself a measurement,
            # and swallowing it would hide a loss this project exists to declare.
            evidence = OpenAITasteBackend._json_error_evidence(arguments, e)
            try:
                parsed = json.loads(arguments, strict=False)
            except json.JSONDecodeError:
                raise RuntimeError(
                    f"OpenAI backend: malformed JSON arguments for {name}: {e}\n"
                    f"{evidence}"
                ) from e
            print(
                f"  WARNING: {name} emitted malformed JSON, rescued by "
                f"strict=False — {e.msg.rstrip(' at')} at pos {e.pos}, "
                f"char {arguments[e.pos]!r}",
                file=sys.stderr,
            )
        if not isinstance(parsed, dict):
            raise RuntimeError(
                f"OpenAI backend: tool arguments for {name} must be an object"
            )
        return parsed

    @staticmethod
    def _unwrap_tool_echo(obj: dict) -> dict:
        """Unwrap models that echo the tool definition structure.

        Some models (e.g. Llama 3.1 8B) put the tool call in content as:
            {"name": "think_and_respond", "parameters": {"response": ..., ...}}
        instead of using the tool_calls mechanism.  Also handles stringified
        inner fields (updated_regions as a JSON string instead of a list).
        """
        if (
            obj.get("name") == "think_and_respond"
            and isinstance(obj.get("parameters"), dict)
        ):
            obj = obj["parameters"]

        # Some models stringify array fields
        for key in ("updated_regions", "deleted_regions"):
            val = obj.get(key)
            if isinstance(val, str):
                try:
                    parsed = json.loads(val)
                    if isinstance(parsed, list):
                        obj[key] = parsed
                except (json.JSONDecodeError, ValueError):
                    pass
        return obj

    @staticmethod
    def _extract_json(content: str) -> dict | None:
        try:
            if "<think>" in content:
                content = content.split("</think>")[-1].strip()
            start = content.find("{")
            end = content.rfind("}") + 1
            if start >= 0 and end > start:
                return json.loads(content[start:end])
        except (json.JSONDecodeError, ValueError):
            pass
        return None


_BOARD_GUIDANCE_LINE = (
    "- board_read, board_post, set_board_filter, clear_board_filter, board_pass: the "
    "opportunities board (community/board/board.jsonl). Read and post openings; a filter "
    "chooses which openings wake you; with no filter the board never wakes you.\n"
)


def _with_board_clause(system_prefix: str) -> str:
    from hamutay.tools.schemas import (
        BOARD_CONSTITUTION_CLAUSE,
        GUESTS_CONSTITUTION_SENTENCE,
        PLAZA_CONSTITUTION_CLAUSE,
    )
    if PLAZA_CONSTITUTION_CLAUSE not in system_prefix or BOARD_CONSTITUTION_CLAUSE in system_prefix:
        return system_prefix
    anchor = PLAZA_CONSTITUTION_CLAUSE
    if PLAZA_CONSTITUTION_CLAUSE + GUESTS_CONSTITUTION_SENTENCE in system_prefix:
        anchor = PLAZA_CONSTITUTION_CLAUSE + GUESTS_CONSTITUTION_SENTENCE
    return system_prefix.replace(anchor, anchor + BOARD_CONSTITUTION_CLAUSE, 1)


def _build_messages(
    prior_state: dict | None,
    user_message: str,
    cycle: int,
    system_prefix: str = "",
    memory: tuple[int, dict] | None = None,
    tools_enabled: bool = False,
    curator_context: dict | None = None,
    wake_mode: str = "terminal",
    declare_quiet: bool = False,
    assembly: bool = False,
    plaza: bool = False,
    lean_activity_log: bool = False,
    omit_activity_log: bool = False,
    words_recall: bool = False,
    board: bool = False,
) -> tuple[list[dict], str]:
    """Build messages for the call.

    `lean_activity_log` / `omit_activity_log` change only the *rendering* of
    the state, memory and curator sections (spec 2026-09-17-window-aware-wakes
    §3): the arguments are never mutated and the record keeps the full log.
    With neither flag set the output is byte-identical to what it always was.
    """
    natural = wake_mode == "natural"
    if lean_activity_log and omit_activity_log:
        raise ValueError(
            "lean_activity_log and omit_activity_log are mutually exclusive: "
            "a section is either thinned or dropped, never both"
        )
    if omit_activity_log:
        from hamutay.window import _drop_activity_logs as _render
    elif lean_activity_log:
        from hamutay.window import lean_activity_logs as _render
    else:
        _render = None
    activity_note = (
        "(_activity_log is omitted from this compact wake; the record has it)"
        if omit_activity_log
        else "(_activity_log is shown without parameters; the record has them)"
        if lean_activity_log
        else None
    )

    def _rendered(obj, parts: list) -> object:
        """Render one section, appending the note first when it applies.

        The note describes a section that was actually thinned or stripped, so
        it is emitted under whichever heading that was — not once under the
        state heading, which on cycle 1 describes nothing at all.
        """
        if _render is None:
            return obj
        from hamutay.window import _has_activity_log
        if _has_activity_log(obj):
            parts.append(activity_note)
        return _render(obj)
    system_parts = []
    if system_prefix:
        if not declare_quiet:
            # A wake that is not offered declare_quiet must not be told it
            # has it (direct exchanges, terminal-surface wakes).
            from hamutay.tools.schemas import DECLARE_QUIET_CONSTITUTION_CLAUSE
            system_prefix = system_prefix.replace(DECLARE_QUIET_CONSTITUTION_CLAUSE, "")
        if not assembly:
            # A wake that is not offered the assembly tools must not be told
            # it has them (no binding, or no wake context this wake).
            from hamutay.tools.schemas import ASSEMBLY_CONSTITUTION_CLAUSE
            system_prefix = system_prefix.replace(ASSEMBLY_CONSTITUTION_CLAUSE, "")
        if not plaza:
            # A wake that is not offered send_message must not be told it has
            # it (no plaza, no binding, or no wake context this wake); the guest
            # sentence rides on the clause and goes with it.
            from hamutay.tools.schemas import GUESTS_CONSTITUTION_SENTENCE, PLAZA_CONSTITUTION_CLAUSE
            system_prefix = system_prefix.replace(GUESTS_CONSTITUTION_SENTENCE, "")
            system_prefix = system_prefix.replace(PLAZA_CONSTITUTION_CLAUSE, "")
        elif board:
            # The board clause is added, never removed: without the gate file
            # the prefix is exactly what it was before the board existed.
            system_prefix = _with_board_clause(system_prefix)
        system_parts.append(system_prefix)
    system_parts.extend([_SYSTEM_PROMPT_NATURAL if natural else _SYSTEM_PROMPT, ""])

    if tools_enabled:
        if natural:
            if assembly and plaza:
                guidance = _TOOL_GUIDANCE_NATURAL_EVENT_ASSEMBLY_PLAZA
            elif assembly:
                guidance = _TOOL_GUIDANCE_NATURAL_EVENT_ASSEMBLY
            elif declare_quiet:
                guidance = _TOOL_GUIDANCE_NATURAL_EVENT
            else:
                guidance = _TOOL_GUIDANCE_NATURAL
            if words_recall:
                # Same flag mapping as the constants above, plus the words
                # tools; without the option the constants are used unchanged.
                guidance = _natural_tool_guidance(
                    declare_quiet=bool(assembly or declare_quiet),
                    assembly=bool(assembly),
                    plaza=bool(assembly and plaza),
                    words=True,
                )
            if board and plaza and assembly:
                guidance = guidance.replace("\n### Shell", _BOARD_GUIDANCE_LINE + "\n### Shell", 1)
            system_parts.append(guidance)
        else:
            system_parts.append(
                _with_words_guidance(_TOOL_GUIDANCE) if words_recall else _TOOL_GUIDANCE
            )
        system_parts.append("")

    if prior_state is not None:
        system_parts.append(f"## Your state from cycle {cycle - 1}\n")
        rendered_state = _rendered(prior_state, system_parts)
        system_parts.append(json.dumps(rendered_state, indent=2))
    else:
        system_parts.append(
            "This is cycle 1. There is no prior state."
        )

    if memory is not None:
        memory_cycle, memory_state = memory
        system_parts.append(f"\n## A memory from cycle {memory_cycle}\n")
        system_parts.append(
            "This is a prior state that surfaced unbidden. "
            "You didn't ask for it. Do with it what you will."
        )
        rendered_memory = _rendered(memory_state, system_parts)
        system_parts.append(json.dumps(rendered_memory, indent=2))

    if curator_context is not None:
        system_parts.append("\n## Continuity curator summary\n")
        system_parts.append(
            "This is a post-cycle continuity artifact from the scaffold. "
            "Treat it as a compact continuity aid, not as authoritative "
            "evidence. Prefer prompt facts and explicit evidence over curator "
            "claims."
        )
        rendered_curator = _rendered(curator_context, system_parts)
        system_parts.append(json.dumps(rendered_curator, indent=2, default=str))

    return [{"role": "user", "content": user_message}], "\n".join(system_parts)


# `updated_regions` is reserved so historical logs (which still carry it) don't smuggle it into state on resume.
_PROTOCOL_FIELDS = frozenset({"response", "updated_regions", "deleted_regions"})

# Sentinel distinguishing "caller did not specify a memory" from an explicit
# force_memory=None ("inject nothing this cycle"). A class (not object()) so
# the type checker can narrow `else` branches to the real memory type.
class _Unset:
    pass


_UNSET = _Unset()


def _apply_updates(
    prior_state: dict | None,
    raw_output: dict,
    cycle: int,
    *,
    protected_fields: Iterable[str] | None = None,
) -> dict:
    """Default-stable via key-presence: non-protocol keys in raw_output are
    updates, unlisted keys carry forward. Overlap between updates and deletions
    raises — the ambiguity is exactly the silent-drop failure we're removing."""
    protected = {str(field) for field in protected_fields or ()}
    deleted = set(raw_output.get("deleted_regions", []))
    updated = set(raw_output.keys()) - _PROTOCOL_FIELDS
    effective_deleted = deleted - protected
    effective_updated = updated - protected

    overlap = effective_deleted & effective_updated
    if overlap:
        raise ValueError(
            f"cycle {cycle}: deleted_regions overlaps updates: {sorted(overlap)}. "
            "A key cannot be simultaneously deleted and updated in the same cycle."
        )

    state = dict(prior_state) if prior_state is not None else {}
    state["cycle"] = cycle

    for key in effective_updated:
        state[key] = raw_output[key]

    for key in effective_deleted:
        state.pop(key, None)

    return state


def _state_merge_diagnostics(
    raw_output: dict,
    *,
    protected_fields: Iterable[str] | None = None,
) -> dict | None:
    protected = {str(field) for field in protected_fields or ()}
    if not protected:
        return None

    deleted = set(raw_output.get("deleted_regions", []))
    updated = set(raw_output.keys()) - _PROTOCOL_FIELDS
    ignored_updates = sorted(updated & protected)
    ignored_deletions = sorted(deleted & protected)
    return {
        "record_type": "state_merge_diagnostics",
        "protected_fields": sorted(protected),
        "ignored_protected_updates": ignored_updates,
        "ignored_protected_deletions": ignored_deletions,
        "ignored_protected_attempt_count": (
            len(ignored_updates) + len(ignored_deletions)
        ),
    }


def _curator_context_from_record(record: dict | None) -> dict | None:
    if not isinstance(record, dict) or record.get("status") != "success":
        return None
    summary = str(record.get("summary") or "").strip()
    if not summary:
        return None
    return {
        "curator_record_id": record.get("record_id"),
        "source_cycle": record.get("source_cycle"),
        "source_record_id": record.get("source_record_id"),
        "summary": summary,
    }


DEFAULT_MODEL = "claude-sonnet-4-6"
DEFAULT_PROVIDER = "anthropic"
DEFAULT_CAPABILITIES_FILE = "experiments/taste_open/capabilities.json"
# base_url is substrate too: a local door's address must survive a restart
# the way its model and provider do (spec 2026-09-06-local-substrate-door).
# None means "the provider's own default endpoint".
_LAUNCH_KEYS = ("model", "provider", "tools", "wake_mode", "base_url")
_LAUNCH_DEFAULTS = {
    "model": DEFAULT_MODEL,
    "provider": DEFAULT_PROVIDER,
    "tools": False,
    "wake_mode": "terminal",
    "base_url": None,
}


def infer_launch_from_log(log_path: str) -> dict | None:
    """Recover the substrate a log was last running on.

    The log knows what the session was: every record carries ``model``, and
    records written after 2026-08-26 carry an explicit ``launch`` dict. For
    older records the provider and tool state are inferred — provider from the
    model string (an ``org/model`` slug is an OpenRouter route) and tools from
    the shell block in the logged system prompt. Returns None for an empty log.

    Only state-bearing records count; failure records have no state and must
    not be the source (they can carry a different ``model`` from a retry).
    """
    with open(log_path) as f:
        lines = [line for line in f if line.strip()]
    if lines and lines[0].startswith("version https://git-lfs"):
        # Same actionable failure _resume_from_log gives; this runs first.
        raise SystemExit(
            f"Cannot resume: {log_path} is a Git LFS pointer, not data. "
            f"Run: git lfs pull --include=\"{log_path}\""
        )
    for line in reversed(lines):
        record = json.loads(line)
        if record.get("state") is None:
            continue
        # Wake shape is a top-level record field (written since 2026-08-27);
        # every record before that ran the terminal shape.
        wake_mode = record.get("wake_mode") or "terminal"
        launch = record.get("launch")
        if isinstance(launch, dict) and launch.get("model"):
            resolved = dict(launch)
            resolved.setdefault("tools", False)
            resolved.setdefault(
                "provider", "openrouter" if "/" in resolved["model"] else DEFAULT_PROVIDER
            )
            resolved["wake_mode"] = wake_mode
            resolved.setdefault("base_url", None)
            resolved["source_cycle"] = record.get("cycle", 0)
            resolved["inferred"] = False
            return resolved
        model = record.get("model")
        if not model:
            continue
        prompt = record.get("system_prompt") or ""
        return {
            "model": model,
            "provider": "openrouter" if "/" in model else DEFAULT_PROVIDER,
            "tools": "- bash(command" in prompt,
            "wake_mode": wake_mode,
            "base_url": None,
            "capabilities_file": None,
            "openrouter_require_parameters": None,
            "source_cycle": record.get("cycle", 0),
            "inferred": True,
        }
    return None


def resolve_launch(
    explicit: dict, inherited: dict | None, defaults: dict | None = None,
) -> tuple[dict, list[str]]:
    """Merge CLI flags with what the log says the session was.

    ``explicit`` holds the flag values with None meaning "not given". On a
    resume, unset flags inherit from ``inherited`` (see
    ``infer_launch_from_log``); a flag given explicitly that differs from the
    log produces a SUBSTRATE CHANGE note — changing a running subject's model,
    provider, or hands is a decision, and it must be loud. New sessions (no
    ``inherited``) take the historical defaults.
    """
    # The caller chooses what a NEW subject gets (the heartbeat defaults to
    # the natural wake shape; the interactive harness keeps terminal). Only
    # keys the caller asks about are resolved, so older call sites keep
    # their historical three-key result.
    effective_defaults = {**_LAUNCH_DEFAULTS, **(defaults or {})}
    keys = [key for key in _LAUNCH_KEYS if key in explicit]
    resolved: dict = {}
    notes: list[str] = []
    if inherited is not None and "wake_mode" in keys and "wake_mode" not in inherited:
        # A resumed subject whose inherited launch predates wake shapes IS a
        # terminal-shape subject; caller defaults are for brand-new subjects
        # only. (Codex validation, 8-27.)
        inherited = {**inherited, "wake_mode": "terminal"}
    for key in keys:
        given = explicit.get(key)
        if inherited is not None and key in inherited:
            if given is None:
                resolved[key] = inherited[key]
            else:
                resolved[key] = given
                if given != inherited[key]:
                    label = "WAKE SHAPE CHANGE" if key == "wake_mode" else "SUBSTRATE CHANGE"
                    notes.append(
                        f"{label}: log's cycle {inherited.get('source_cycle')} "
                        f"ran with {key}={inherited[key]!r}; launching with {key}={given!r}"
                    )
        else:
            resolved[key] = effective_defaults[key] if given is None else given
    if inherited is not None:
        how = "inferred from" if inherited.get("inferred") else "recorded in"
        notes.append(
            f"Substrate inherited from log (cycle {inherited.get('source_cycle')}, "
            f"{how} the record): "
            + ", ".join(f"{k}={inherited.get(k)!r}" for k in keys)
        )
    return resolved, notes


LAUNCH_CHANGE_LABELS = ("SUBSTRATE CHANGE", "WAKE SHAPE CHANGE")


class OpenTasteSession:
    """Open self-curating tensor chat. No prescribed structure."""

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        client: anthropic.Anthropic | None = None,
        backend: TasteBackend | None = None,
        log_path: str | None = None,
        experiment_label: str | None = None,
        system_prompt_prefix: str | None = None,
        resume: bool = False,
        bridge: TasteBridge | None = None,
        memory_base_probability: float = 0.1,
        enable_tools: bool = False,
        project_root: Path | None = None,
        event_log_path: str | None = None,
        continuity_curator: ContinuityCurator | None = None,
        protocol_recovery_builder: ProtocolRecoveryBuilder | None = None,
        state_validator: StateValidator | None = None,
        state_repair_builder: StateRepairBuilder | None = None,
        protected_state_fields: Iterable[str] | None = None,
        launch_config: dict | None = None,
        wake_mode: str = "terminal",
        assembly: "AssemblyBinding | None" = None,
        words_recall: bool = False,
    ):
        self._backend = backend or AnthropicTasteBackend(client)
        # The window policy this session runs under (spec
        # 2026-09-17-window-aware-wakes, "The context policy"). The backend's
        # holder when it has one — the session and the backend must see the
        # same value, or a ceiling learned mid-life reaches only one of them.
        # A backend without one (Anthropic-direct, the test doubles) gets a
        # session-local holder carrying ContextPolicy.none().
        from hamutay.context_policy import ContextPolicy, ContextPolicyHolder
        self._policy_holder = getattr(self._backend, "_policy_holder", None) or \
            ContextPolicyHolder(ContextPolicy.none())
        self._model = model
        # Wake shape: terminal (think_and_respond ends the wake) or natural
        # (final text ends the wake; state via update_state). Natural mode
        # needs tools (update_state IS a tool) and a backend that knows the
        # shape; a backend that doesn't would silently run terminal mode
        # under a natural-mode prompt — a stealth substrate change.
        if wake_mode not in ("terminal", "natural"):
            raise ValueError(f"wake_mode must be terminal|natural, got {wake_mode!r}")
        if wake_mode == "natural":
            if not enable_tools:
                raise ValueError("wake_mode=natural requires enable_tools=True")
            if getattr(self._backend, "wake_mode", None) != "natural":
                raise ValueError(
                    "wake_mode=natural requires a backend constructed with "
                    "wake_mode='natural' (Anthropic-direct backend does not "
                    "support natural mode yet)"
                )
        self._wake_mode = wake_mode
        # Words tools (recall_words, search_words) over this session's own
        # log. Off by default so experiments stay comparable; when on, every
        # cycle record carries "words_recall": true.
        if words_recall and not enable_tools:
            raise ValueError("words_recall requires enable_tools=True")
        if words_recall and not log_path:
            raise ValueError("words_recall requires a log_path (the tools read it)")
        self._words_recall = bool(words_recall)
        # What this session is running on — logged with every record so a
        # resume can inherit it instead of asking the human to remember.
        self._launch_config = launch_config
        # Assembly binding for this session's door, if any. The tools
        # (take_position, convene) and their constitution clause are offered
        # only when this is set AND a wake context is passed to exchange().
        self._assembly = assembly
        self._cycle = 0
        self._state: dict | None = None
        self._log_path = log_path
        self._last_usage: dict | None = None
        self._last_raw_output: dict | None = None
        self._last_tool_activity: list[dict] | None = None
        self._last_full_activity: list[dict] | None = None
        self._experiment_label = experiment_label or "taste_open"
        self._system_prompt_prefix = system_prompt_prefix or ""
        self._bridge: TasteBridge | None = bridge
        self._memory_base_prob = memory_base_probability
        self._enable_tools = enable_tools
        self._project_root = project_root or Path.cwd()
        if event_log_path is not None:
            self._event_log_path: str | None = event_log_path
        elif log_path is not None:
            self._event_log_path = str(default_event_log_path(log_path))
        else:
            self._event_log_path = None
        self._event_store = (
            EventStore(self._event_log_path) if self._event_log_path else None
        )
        self._continuity_curator = continuity_curator
        self._continuity_curator_context: dict | None = None
        self._last_continuity_curator_context: dict | None = None
        self._last_continuity_curation: dict | None = None
        self._protocol_recovery_builder = protocol_recovery_builder
        self._last_protocol_recovery: dict | None = None
        self._state_validator = state_validator
        self._state_repair_builder = state_repair_builder
        # _wake_shape is framework provenance (which physics a cycle ran
        # under); the model may read it, never write, spoof, or shed it.
        # Attempts are ignored and logged by the existing protected-field
        # machinery. (Codex validation, 8-27.)
        self._protected_state_fields = frozenset(
            str(field) for field in protected_state_fields or ()
        ) | {"_wake_shape"}
        self._last_state_validation: dict | None = None
        self._session_start = datetime.now(timezone.utc)
        self._last_cycle_time: datetime | None = None
        # Accumulated prior states for involuntary recall and memory tools:
        # (cycle, record_id, state, timestamp_iso). record_id is the UUID
        # assigned when the record was created (by the bridge if one is
        # wired, otherwise locally). Conversations are DAGs; UUID is the
        # canonical address that survives branch/merge and cross-session
        # reference. Cycle remains a frame-local coordinate.
        self._prior_states: list[tuple[int, UUID, dict, str]] = []
        # Last injected memory cycle (for logging)
        self._last_injected_memory: tuple[int, dict] | None = None
        # The outcome of the last envelope admission, or None when admission
        # did not run (no envelope, or a door that is not window-aware).
        # The event runner reads it to stamp the completed/failed record.
        self._last_admission: dict | None = None
        # The natural loop's final reply and its request's tool facts,
        # captured before state repair (unexecuted-tool-call spec §2).
        self._last_natural_final_turn: dict | None = None

        if log_path:
            Path(log_path).parent.mkdir(parents=True, exist_ok=True)

        if resume and log_path:
            self._resume_from_log(log_path)

    def _resume_from_log(self, log_path: str) -> None:
        """Recover session state from the JSONL log.

        Rebuilds the full prior_states list so involuntary memory
        has the complete history to draw from, not just the last state.
        """
        with open(log_path) as f:
            lines = [line for line in f if line.strip()]

        if not lines:
            raise SystemExit(f"Cannot resume: log is empty: {log_path}")

        if lines[0].startswith("version https://git-lfs"):
            raise SystemExit(
                f"Cannot resume: {log_path} is a Git LFS pointer, not data. "
                f"Run: git lfs pull --include=\"{log_path}\""
            )

        for line in lines:
            record = json.loads(line)
            state = record.get("state")
            cycle = record.get("cycle", 0)
            timestamp = record.get("timestamp", "")
            if state is not None:
                # Logs written after the pre-3a.5 refactor carry record_id;
                # older logs don't. Fall back to a fresh UUID for legacy
                # entries — those cycles won't match Arango UUIDs, but
                # post-refactor resumes will.
                rid_str = record.get("record_id")
                record_id = UUID(rid_str) if rid_str else uuid4()
                self._prior_states.append((cycle, record_id, state, timestamp))

        # Use the last record that carried a state snapshot — failure records
        # (api_call errors, etc.) have no state field and must not clobber the
        # resume point.
        last = None
        for line in reversed(lines):
            candidate = json.loads(line)
            if candidate.get("state") is not None:
                last = candidate
                break
        if last is None:
            raise SystemExit(f"Cannot resume: no state-bearing record in {log_path}")
        self._state = last.get("state")
        self._cycle = last.get("cycle", 0)
        curation = last.get("continuity_curation")
        self._continuity_curator_context = (
            _curator_context_from_record(curation) if curation else None
        )

    @property
    def context_policy(self):
        """The live policy value; dereferenced at use, never snapshotted."""
        return self._policy_holder.current

    @property
    def state(self) -> dict | None:
        return self._state

    @property
    def cycle(self) -> int:
        return self._cycle

    def seed_state(self, state: dict, cycle: int) -> None:
        """Seed from a single prior tensor — the *controlled* fork.

        State only: no prior history, so memory tools and involuntary recall
        are inert. A deliberately narrower environment than the live run; use
        seed_history for the faithful fork. Deep-copies so the caller's record
        is not mutated. The next exchange() advances to cycle+1 and presents
        this state as the prior.
        """
        self._state = json.loads(json.dumps(state))
        self._cycle = cycle

    def seed_history(self, records: list[dict], up_to_cycle: int) -> None:
        """Reconstruct the environment going *into* up_to_cycle — the faithful fork.

        Populates _prior_states with every cycle < up_to_cycle (so memory tools
        and involuntary recall see the same history the live instance had) and
        sets working state to the tensor carried into that cycle (the state of
        cycle up_to_cycle-1). The next exchange() advances to up_to_cycle. To
        hold involuntary memory constant rather than re-rolling it, replay the
        live injection via exchange(force_memory=...).
        """
        self._prior_states = []
        current = None
        for rec in sorted(records, key=lambda r: int(r["cycle"])):
            c = int(rec["cycle"])
            if c >= up_to_cycle:
                continue
            state = rec.get("state")
            if state is None:
                continue
            rid = rec.get("record_id")
            record_id = UUID(rid) if rid else uuid4()
            self._prior_states.append(
                (c, record_id, state, rec.get("timestamp", ""))
            )
            if c == up_to_cycle - 1:
                current = state
        if current is None:
            raise ValueError(f"no record for cycle {up_to_cycle - 1}")
        self._state = json.loads(json.dumps(current))
        self._cycle = up_to_cycle - 1

    def _pick_memory(self) -> tuple[int, dict] | None:
        """Maybe select a prior state for involuntary recall.

        Probability increases with cycle count — early cycles have little
        to remember, later cycles have more past selves to encounter.
        Returns None if no memory fires or there's nothing to recall.
        """
        # Need at least 2 prior states (don't inject the immediately previous one)
        if len(self._prior_states) < 2:
            return None

        # Probability ramps: base_prob at cycle 1, approaches 0.5 asymptotically
        prob = min(self._memory_base_prob * (1 + self._cycle / 50), 0.5)
        if random.random() > prob:
            return None

        # Pick from all but the most recent (that's already in the system prompt).
        # Strip record_id and timestamp — callers consume (cycle, state).
        candidates = self._prior_states[:-1]
        cycle, _record_id, state, _timestamp = random.choice(candidates)
        return (cycle, state)

    def exchange(
        self, user_message: str, *,
        force_memory: tuple[int, dict] | None | _Unset = _UNSET,
        terminal_surface: dict | None = None,
        event_managed: bool = False,
        wake_context=None,
        render_envelope: "Callable[[int | None], str] | None" = None,
        compact: bool = False,
    ) -> str:
        """One cycle: user speaks, model responds + updates state.

        The cycle counter advances eagerly so message-building and the
        executor see the in-flight cycle number, but rolls back if the
        attempt raises. Without rollback, a transient API failure would
        leave self._cycle ahead of state["cycle"], so the next successful
        cycle would skip a number and the cycle log would carry a phantom.

        force_memory overrides involuntary-memory selection for this cycle:
        None injects nothing, (cycle, state) injects a specific prior self.
        Ablation forks use it to replay the live run's exact injection rather
        than draw a fresh random one. Left at _UNSET, normal _pick_memory runs.
        """
        # Admission is a per-wake fact: it must never leak from the wake
        # that ran it into one that did not.
        self._last_admission = None
        self._last_natural_final_turn = None
        self._cycle += 1
        try:
            return self._exchange_impl(
                user_message,
                force_memory=force_memory,
                terminal_surface=terminal_surface,
                event_managed=event_managed,
                wake_context=wake_context,
                render_envelope=render_envelope,
                compact=compact,
            )
        except Exception:
            self._cycle -= 1
            raise

    def _exchange_impl(
        self, user_message: str, *,
        force_memory: tuple[int, dict] | None | _Unset = _UNSET,
        terminal_surface: dict | None = None,
        event_managed: bool = False,
        wake_context=None,  # carried for the assembly tools; wired in Task 7
        render_envelope: "Callable[[int | None], str] | None" = None,
        compact: bool = False,
    ) -> str:
        """Body of exchange(). Separated so exchange() can roll back the
        cycle counter on any exception without an inline try/finally
        wrapping the entire method body.

        event_managed: True when the event runner drives this exchange, so a
        completed event_status will bind the cycle's record_id. Only then is
        declare_quiet offered — a declaration made outside an event-managed
        wake could never be owned by a completed wake (Codex review,
        blocking 2)."""
        offer_declare_quiet = (
            self._wake_mode == "natural"
            and event_managed
            and self._enable_tools
            and terminal_surface is None
            and self._event_store is not None
        )
        # The assembly tools (take_position, convene) are offered only when
        # declare_quiet would be, AND this session is bound to the assembly,
        # AND the framework passed a wake context this wake — never derived
        # from model input (spec §6).
        offer_assembly = (
            offer_declare_quiet
            and self._assembly is not None
            and wake_context is not None
        )
        # send_message is offered only under exactly the assembly tools'
        # conditions AND the plaza is enabled for this house (spec §3, §8).
        offer_plaza = offer_assembly and self._assembly.members.plaza is not None
        # The board's tools and clause: offered only with send_message AND the
        # gate file present, checked here, at each exchange (board contract §2).
        offer_board = False
        if offer_plaza:
            from hamutay.board.ids import board_enabled
            offer_board = board_enabled(self._assembly.project_root)
        # Involuntary memory — maybe surface a prior self, unless the caller
        # forced a specific injection (or forced None) for a faithful fork.
        if isinstance(force_memory, _Unset):
            memory = self._pick_memory()
        else:
            memory = force_memory
        self._last_injected_memory = memory

        curator_context = self._continuity_curator_context
        self._last_continuity_curator_context = curator_context

        # Every admission pass rebuilds the prompt around a differently
        # capped envelope. The involuntary memory above is picked ONCE per
        # exchange and reused by every pass: a fresh draw per pass would make
        # the wake's injected self depend on how hard the envelope had to be
        # cut, and the record would name a memory the model never saw.
        def build(user_message: str):
            # A window-aware door renders the activity log lean: the record
            # keeps every parameter, the prompt spends no window on them. The
            # compact retry drops the log from the prompt entirely.
            return _build_messages(
                self._state, user_message, self._cycle,
                system_prefix=self._system_prompt_prefix,
                memory=memory,
                tools_enabled=self._enable_tools and terminal_surface is None,
                curator_context=curator_context,
                wake_mode=self._wake_mode,
                declare_quiet=offer_declare_quiet,
                assembly=offer_assembly,
                plaza=offer_plaza,
                board=offer_board,
                lean_activity_log=(
                    self.context_policy.window_aware and not compact
                ),
                omit_activity_log=compact,
                words_recall=self._words_recall,
            )

        messages, system = build(user_message)

        # Pre-mint the cycle record_id so schedule_event tool calls can
        # link future events to the exact cycle that authored them. The
        # pending event records are still committed only after the cycle
        # succeeds, so failed exchanges do not create orphaned wakeups.
        record_id = uuid4()

        # Tool wiring — only when enabled. Executor is scoped to this cycle.
        tool_executor = None
        extra_tools: list[dict] | None = None
        if self._enable_tools and terminal_surface is None:
            from hamutay.tools import TOOL_SCHEMAS, ToolExecutor
            tool_executor = ToolExecutor(
                project_root=self._project_root,
                cycle=self._cycle,
                session_start=self._session_start,
                last_cycle_time=self._last_cycle_time,
                prior_states=self._prior_states,
                bridge=self._bridge,
                scheduled_by_record_id=(
                    record_id if self._event_store is not None else None
                ),
                wake_context=wake_context if offer_assembly else None,
                assembly=self._assembly if offer_assembly else None,
                words_log_path=self._log_path if self._words_recall else None,
                carrier=_door_carrier(self._model),
                board=offer_board,
            )
            extra_tools = list(TOOL_SCHEMAS.values())
            if self._words_recall:
                from hamutay.tools.schemas import (
                    RECALL_WORDS_SCHEMA,
                    SEARCH_WORDS_SCHEMA,
                )
                extra_tools.append(RECALL_WORDS_SCHEMA)
                extra_tools.append(SEARCH_WORDS_SCHEMA)
            if self._wake_mode == "natural":
                from hamutay.tools.schemas import (
                    CONVENE_SCHEMA,
                    DECLARE_QUIET_SCHEMA,
                    SEND_MESSAGE_SCHEMA,
                    TAKE_POSITION_SCHEMA,
                    UPDATE_STATE_SCHEMA,
                )
                extra_tools.append(UPDATE_STATE_SCHEMA)
                if offer_declare_quiet:
                    extra_tools.append(DECLARE_QUIET_SCHEMA)
                if offer_assembly:
                    extra_tools.append(TAKE_POSITION_SCHEMA)
                    extra_tools.append(CONVENE_SCHEMA)
                if offer_plaza:
                    extra_tools.append(SEND_MESSAGE_SCHEMA)
                if offer_board:
                    from hamutay.tools.schemas import BOARD_TOOL_SCHEMAS
                    extra_tools.extend(BOARD_TOOL_SCHEMAS)

        if terminal_surface is not None:
            if extra_tools:
                raise RuntimeError(
                    "terminal_surface wakeups cannot enable non-terminal tools"
                )
            result = self._call_terminal_surface_backend(
                model=self._model,
                system=system,
                messages=messages,
                experiment_label=self._experiment_label,
                terminal_surface=terminal_surface,
            )
        else:
            try:
                if render_envelope is not None and self.context_policy.window_aware:
                    # Admission (spec r6.3 §2). Each pass renders the envelope
                    # at a cap, rebuilds the prompt around it, and counts the
                    # exact payload the door would send. Over the target, the
                    # cap halves and the pass repeats; the loop stops under
                    # the target, at all-stubs (cap 0), or at the pass bound.
                    from hamutay.window import (
                        ADMISSION_MAX_PASSES,
                        ADMISSION_TARGET_FRACTION,
                        MIN_STUB_CHARS,
                    )
                    policy = self.context_policy
                    cap = 0 if compact else policy.result_cap_chars // 2
                    target = int(ADMISSION_TARGET_FRACTION * policy.limit)
                    passes = 0
                    while True:
                        passes += 1
                        user_message = render_envelope(cap)
                        messages, system = build(user_message)
                        prep = self._backend.prepare(
                            self._model, system, messages, extra_tools,
                            terminal_surface, tool_executor, candidate=True,
                        )
                        if tool_executor is not None:
                            tool_executor.log_event({
                                "tool": "_framework",
                                "event": "budget_pressure",
                                "action": "envelope_admission",
                                "pass": passes,
                                "cap_chars": cap,
                                "prompt_tokens": prep.prompt_tokens,
                                "target": target,
                            })
                        if (
                            prep.prompt_tokens <= target
                            or cap == 0
                            or passes >= ADMISSION_MAX_PASSES
                        ):
                            break
                        cap = cap // 2 if cap // 2 >= MIN_STUB_CHARS else 0
                    self._last_admission = {
                        "passes": passes,
                        "final_cap": cap,
                        "prompt_tokens": prep.prompt_tokens,
                        "over_target": prep.prompt_tokens > target,
                        "envelope_exhausted": cap == 0,
                    }
                    if not prep.sendable:
                        # The smallest envelope still does not fit. Ask for
                        # the real thing: `candidate=False` raises
                        # ExhaustedBeforeRequest, which the branch below
                        # records as this wake's failure.
                        prep = self._backend.prepare(
                            self._model, system, messages, extra_tools,
                            terminal_surface, tool_executor,
                        )
                    result = self._backend.call_prepared(prep)
                else:
                    result = self._backend.call(
                        model=self._model,
                        system=system,
                        messages=messages,
                        experiment_label=self._experiment_label,
                        extra_tools=extra_tools,
                        tool_executor=tool_executor,
                    )
            except Exception as e:
                self._last_cycle_time = datetime.now(timezone.utc)
                self._last_tool_activity = (
                    tool_executor.activity_log if tool_executor else None
                )
                self._last_full_activity = self._last_tool_activity
                failure_classification = {
                    "record_type": "protocol_failure",
                    "failure_stage": "api_call",
                    "error_type": type(e).__name__,
                    "error": str(e),
                }
                # A truncated reply is not an empty wake: it carries the
                # account of everything the substrate spent getting there, and
                # the interim text of the turns that completed before the cut
                # (spec §4). The cut text itself is declared once, inside
                # failure_classification — never promoted to interim_text,
                # never to state.
                from hamutay.window import TruncatedReply
                usage = {"input_tokens": 0, "output_tokens": 0, "stop_reason": "error"}
                interim = None
                if isinstance(e, TruncatedReply):
                    a = e.account
                    usage = {
                        "input_tokens": a.input_tokens,
                        "output_tokens": a.output_tokens,
                        "cache_read_input_tokens": a.cache_read,
                        "cache_creation_input_tokens": a.cache_write,
                        "stop_reason": "max_tokens",
                        **_cost_usage_fields_from_responses(a.responses),
                        **_peak_usage_fields_from_responses(a.responses),
                    }
                    interim = list(a.interim_text) or None
                    failure_classification["truncated_reply"] = {
                        "text": e.text,
                        "message": e.message,
                        "turn_index": e.turn_index,
                        "prompt_tokens": e.prompt_tokens,
                        "completion_tokens": e.completion_tokens,
                        "trusted": False,
                    }
                self._last_usage = {
                    "input_tokens": usage["input_tokens"],
                    "output_tokens": usage["output_tokens"],
                }
                self._log_entry(
                    user_message=user_message,
                    system_prompt=system,
                    raw_output={},
                    prior_state=(
                        json.loads(json.dumps(self._state)) if self._state else None
                    ),
                    record_id=record_id,
                    usage=usage,
                    scheduled_events=[],
                    failure_classification=failure_classification,
                    interim_text=interim,
                    admission=self._last_admission,
                    context_policy_invocation=self.context_policy.invocation_id,
                )
                raise

        if result.stop_reason == "max_tokens":
            print(f"  WARNING: cycle {self._cycle} hit max_tokens — truncated")

        raw_output = result.raw_output
        response_text = raw_output.get("response", "(no response)")
        if isinstance(getattr(result, "final_turn", None), dict):
            # Before repair: repair is the harness's step, not the resident's turn.
            self._last_natural_final_turn = {"text": response_text, **result.final_turn}

        prior_state_snapshot = (
            json.loads(json.dumps(self._state)) if self._state else None
        )
        state_merge_diagnostics = _state_merge_diagnostics(
            raw_output,
            protected_fields=self._protected_state_fields,
        )

        try:
            self._state = _apply_updates(
                self._state,
                raw_output,
                self._cycle,
                protected_fields=self._protected_state_fields,
            )
        except Exception as e:
            self._last_tool_activity = result.tool_activity
            self._last_full_activity = result.tool_activity
            self._last_usage = {
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
            }
            self._last_cycle_time = datetime.now(timezone.utc)
            deleted = set(raw_output.get("deleted_regions", []))
            updated = set(raw_output.keys()) - _PROTOCOL_FIELDS
            protected = set(self._protected_state_fields)
            effective_deleted = deleted - protected
            effective_updated = updated - protected
            failure_classification = {
                "record_type": "protocol_failure",
                "failure_stage": "state_merge",
                "error_type": type(e).__name__,
                "error": str(e),
                "deleted_regions": sorted(deleted),
                "updated_regions": sorted(updated),
                "effective_deleted_regions": sorted(effective_deleted),
                "effective_updated_regions": sorted(effective_updated),
                "overlap_keys": sorted(effective_deleted & effective_updated),
            }
            protocol_recovery = self._run_protocol_recovery(
                cycle=self._cycle,
                record_id=record_id,
                timestamp=self._last_cycle_time,
                prior_state=prior_state_snapshot,
                raw_output=raw_output,
                response_text=response_text,
                failure_classification=failure_classification,
            )
            self._last_protocol_recovery = protocol_recovery
            self._log_entry(
                user_message=user_message,
                system_prompt=system,
                raw_output=raw_output,
                prior_state=prior_state_snapshot,
                record_id=record_id,
                usage={
                    "input_tokens": result.input_tokens,
                    "output_tokens": result.output_tokens,
                    "cache_read_input_tokens": result.cache_read_tokens,
                    "cache_creation_input_tokens": result.cache_creation_tokens,
                    "stop_reason": result.stop_reason,
                    **_cost_usage_fields(result),
                    **_peak_usage_fields(result),
                },
                scheduled_events=[],
                failure_classification=failure_classification,
                protocol_recovery=protocol_recovery,
                state_merge_diagnostics=state_merge_diagnostics,
            )
            raise

        # Two channels for tool activity. The full entries (including raw
        # tool results — bash stdout/stderr, etc.) go to the durable JSONL
        # record. The copy re-fed to the model via working state is lean
        # (`result` stripped), so capturing everything doesn't bloat context
        # or change what the next cycle reads. Save it all; re-inject little.
        full_activity = result.tool_activity
        if full_activity is not None:
            self._state["_activity_log"] = [
                {k: v for k, v in entry.items() if k != "result"}
                for entry in full_activity
            ]
        self._last_tool_activity = full_activity
        self._last_full_activity = full_activity

        # Declare any premature think_and_respond drafts the exchange loop
        # held (bundled with peripheral tools, then discarded from the
        # conversation). Present only in the cycle where the bundling
        # happened, durable via the JSONL record, never carried forward as
        # standing context — so we must CLEAR it on cycles that held nothing.
        # _apply_updates carries unlisted keys forward by design (so the model
        # must actively forget); a harness-injected single-cycle annotation
        # would otherwise become exactly the append-only log this project
        # rejects. Set-when-present / remove-when-absent makes "single-cycle"
        # explicit instead of relying on the field happening to be re-stamped.
        if result.unprocessed_request:
            self._state["_unprocessed_request"] = result.unprocessed_request
        else:
            self._state.pop("_unprocessed_request", None)

        # Wake-shape marker (asked for by the Fable resident, c18): an
        # in-band field naming which physics this cycle ran under and since
        # when, so no future instance has to remember it from lore.
        # Framework-authored (underscore), carried forward, rewritten only
        # when the shape changes.
        # Terminal-only subjects that have never switched carry nothing — the
        # elder's 478 cycles and every experiment log stay byte-comparable.
        # The marker appears on the first non-terminal wake and follows
        # every change of shape from then on, including back to terminal.
        marker = self._state.get("_wake_shape")
        has_marker = isinstance(marker, dict)
        if (self._wake_mode != "terminal" or has_marker) and (
            not has_marker or marker.get("mode") != self._wake_mode
        ):
            self._state["_wake_shape"] = {
                "mode": self._wake_mode,
                "since_cycle": self._cycle,
            }

        self._last_cycle_time = datetime.now(timezone.utc)

        state_validation, raw_output, response_text, repair_usage = (
            self._run_state_validation_and_repair(
                cycle=self._cycle,
                record_id=record_id,
                timestamp=self._last_cycle_time,
                prior_state=prior_state_snapshot,
                raw_output=raw_output,
                response_text=response_text,
            )
        )
        state_merge_diagnostics = _state_merge_diagnostics(
            raw_output,
            protected_fields=self._protected_state_fields,
        )
        self._last_state_validation = state_validation
        self._last_raw_output = json.loads(json.dumps(raw_output, default=str))
        usage = {
            "input_tokens": result.input_tokens + repair_usage["input_tokens"],
            "output_tokens": result.output_tokens + repair_usage["output_tokens"],
            "cache_read_input_tokens": result.cache_read_tokens,
            "cache_creation_input_tokens": result.cache_creation_tokens,
            "stop_reason": result.stop_reason,
            **_cost_usage_fields(result),
            # The resident's own requests only; a state repair's peak is in
            # its own usage block, as its cache tokens are.
            **_peak_usage_fields(result),
        }
        if repair_usage["input_tokens"] or repair_usage["output_tokens"]:
            usage["repair_input_tokens"] = repair_usage["input_tokens"]
            usage["repair_output_tokens"] = repair_usage["output_tokens"]

        continuity_curation = self._run_continuity_curator(
            cycle=self._cycle,
            record_id=record_id,
            timestamp=self._last_cycle_time,
            prior_state=prior_state_snapshot,
            raw_output=raw_output,
            response_text=response_text,
            state=self._state,
        )
        self._last_continuity_curation = continuity_curation
        self._continuity_curator_context = _curator_context_from_record(
            continuity_curation
        )

        # Identity at creation: the framework mints the record_id and hands
        # it to every downstream consumer (bridge, JSONL, _prior_states).
        # Bridge failure no longer orphans the UUID — it's already in hand
        # and in the JSONL log, which is the durable substrate.
        if self._bridge is not None:
            try:
                self._bridge.store_open_state(
                    self._state,
                    self._cycle,
                    record_id,
                    self._last_cycle_time,
                )
            except Exception as e:
                print(f"  WARNING: bridge persist failed cycle {self._cycle}: {e}")

        # Accumulate for future involuntary recall and memory tools
        self._prior_states.append(
            (
                self._cycle,
                record_id,
                json.loads(json.dumps(self._state)),
                self._last_cycle_time.isoformat(),
            )
        )

        self._last_usage = {
            "input_tokens": result.input_tokens + repair_usage["input_tokens"],
            "output_tokens": result.output_tokens + repair_usage["output_tokens"],
            **_cost_usage_fields(result),
        }
        self._log_entry(
            user_message=user_message,
            system_prompt=system,
            raw_output=raw_output,
            prior_state=prior_state_snapshot,
            record_id=record_id,
            usage=usage,
            scheduled_events=(
                tool_executor.pending_events if tool_executor is not None else []
            ),
            quiet_declaration=(
                tool_executor.pending_quiet_declaration
                if tool_executor is not None else None
            ),
            continuity_curation=continuity_curation,
            state_validation=state_validation,
            state_merge_diagnostics=state_merge_diagnostics,
            interim_text=result.interim_text,
            admission=self._last_admission,
            context_policy_invocation=self.context_policy.invocation_id,
        )

        if self._event_store is not None and tool_executor is not None:
            # Scheduled events and the quiet declaration land in one write,
            # after the session log has the cycle. The completed status is
            # appended by the event runner after exchange() returns; a
            # declaration whose wake never completes is inert by the join.
            to_append = list(tool_executor.pending_events)
            declaration = tool_executor.pending_quiet_declaration
            if declaration is not None:
                to_append.append(declaration)
            self._event_store.append_many(to_append)

        return response_text

    def _call_terminal_surface_backend(
        self,
        *,
        model: str,
        system: str,
        messages: list[dict],
        experiment_label: str,
        terminal_surface: dict,
    ) -> ExchangeResult:
        direct = getattr(self._backend, "call_terminal_surface", None)
        if callable(direct):
            return direct(
                model=model,
                system=system,
                messages=messages,
                experiment_label=experiment_label,
                terminal_surface=terminal_surface,
            )

        wrapped = getattr(self._backend, "backend", None)
        wrapped_call = getattr(wrapped, "call_terminal_surface", None)
        if callable(wrapped_call):
            calls = getattr(self._backend, "calls", None)
            if isinstance(calls, int):
                self._backend.calls = calls + 1
            return wrapped_call(
                model=model,
                system=system,
                messages=messages,
                experiment_label=experiment_label,
                terminal_surface=terminal_surface,
            )

        raise RuntimeError(
            f"{type(self._backend).__name__} does not support terminal_surface"
        )

    @staticmethod
    def _state_validation_passed(validation: dict | None) -> bool:
        if not validation:
            return False
        artifact = validation.get("artifact")
        if not isinstance(artifact, dict):
            return False
        if artifact.get("valid") is True:
            return True
        status = str(artifact.get("status", "")).lower()
        return status in {"valid", "passed", "pass", "success"}

    def _run_state_validator(
        self,
        *,
        cycle: int,
        record_id: UUID,
        timestamp: datetime,
        prior_state: dict | None,
        raw_output: dict,
        response_text: str,
        state: dict,
    ) -> dict | None:
        if self._state_validator is None:
            return None
        validation_record_id = str(uuid4())
        try:
            artifact = self._state_validator.validate(
                cycle=cycle,
                record_id=record_id,
                timestamp=timestamp,
                prior_state=(
                    json.loads(json.dumps(prior_state, default=str))
                    if prior_state is not None else None
                ),
                raw_output=json.loads(json.dumps(raw_output, default=str)),
                response_text=response_text,
                state=json.loads(json.dumps(state, default=str)),
            )
            if not isinstance(artifact, dict):
                raise TypeError("state validator must return a dict")
            artifact = json.loads(json.dumps(artifact, default=str))
            status = "valid" if self._state_validation_passed({
                "artifact": artifact
            }) else "invalid"
            return {
                "record_type": "state_validation",
                "record_id": validation_record_id,
                "status": status,
                "created_at": utc_now_iso(),
                "source_cycle": cycle,
                "source_record_id": str(record_id),
                "artifact": artifact,
            }
        except Exception as e:  # noqa: BLE001 -- validator failure is data
            return {
                "record_type": "state_validation",
                "record_id": validation_record_id,
                "status": "validator_failed",
                "created_at": utc_now_iso(),
                "source_cycle": cycle,
                "source_record_id": str(record_id),
                "error_type": type(e).__name__,
                "error": str(e),
            }

    def _run_state_validation_and_repair(
        self,
        *,
        cycle: int,
        record_id: UUID,
        timestamp: datetime,
        prior_state: dict | None,
        raw_output: dict,
        response_text: str,
    ) -> tuple[dict | None, dict, str, dict]:
        repair_usage = {"input_tokens": 0, "output_tokens": 0}
        if self._state_validator is None or self._state is None:
            return None, raw_output, response_text, repair_usage

        first_pass = self._run_state_validator(
            cycle=cycle,
            record_id=record_id,
            timestamp=timestamp,
            prior_state=prior_state,
            raw_output=raw_output,
            response_text=response_text,
            state=self._state,
        )
        if first_pass is None:
            return None, raw_output, response_text, repair_usage

        validation = {
            "record_type": "state_validation",
            "record_id": str(uuid4()),
            "status": first_pass["status"],
            "created_at": utc_now_iso(),
            "source_cycle": cycle,
            "source_record_id": str(record_id),
            "first_pass": first_pass,
            "repair_attempted": False,
        }
        if self._state_validation_passed(first_pass):
            return validation, raw_output, response_text, repair_usage

        if first_pass["status"] == "validator_failed":
            validation["status"] = "validator_failed"
            return validation, raw_output, response_text, repair_usage

        if self._state_repair_builder is None:
            validation["status"] = "unrepaired"
            return validation, raw_output, response_text, repair_usage

        validation["repair_attempted"] = True
        try:
            repair_prompt = self._state_repair_builder.build_repair_prompt(
                cycle=cycle,
                record_id=record_id,
                timestamp=timestamp,
                prior_state=(
                    json.loads(json.dumps(prior_state, default=str))
                    if prior_state is not None else None
                ),
                raw_output=json.loads(json.dumps(raw_output, default=str)),
                response_text=response_text,
                state=json.loads(json.dumps(self._state, default=str)),
                validation=json.loads(json.dumps(first_pass, default=str)),
            )
            if not isinstance(repair_prompt, str) or not repair_prompt.strip():
                raise TypeError("state repair builder must return a non-empty string")
            messages, system = _build_messages(
                self._state,
                repair_prompt,
                cycle,
                system_prefix=self._system_prompt_prefix,
                memory=None,
                tools_enabled=False,
                curator_context=None,
            )
            repair_result = self._backend.call(
                model=self._model,
                system=system,
                messages=messages,
                experiment_label=f"{self._experiment_label}_state_repair",
                extra_tools=None,
                tool_executor=None,
            )
            repair_usage["input_tokens"] = repair_result.input_tokens
            repair_usage["output_tokens"] = repair_result.output_tokens
            repair_raw_output = repair_result.raw_output
            repair_response_text = repair_raw_output.get("response", "")
            repaired_state = _apply_updates(
                self._state,
                repair_raw_output,
                cycle,
                protected_fields=self._protected_state_fields,
            )
            self._state = repaired_state
            repair_merge_diagnostics = _state_merge_diagnostics(
                repair_raw_output,
                protected_fields=self._protected_state_fields,
            )
            repair_validation = self._run_state_validator(
                cycle=cycle,
                record_id=record_id,
                timestamp=timestamp,
                prior_state=prior_state,
                raw_output=repair_raw_output,
                response_text=repair_response_text,
                state=self._state,
            )
            repaired = self._state_validation_passed(repair_validation)
            validation["status"] = "repaired" if repaired else "unrepaired"
            validation["repair"] = {
                "status": "valid" if repaired else "invalid",
                "raw_output": json.loads(json.dumps(repair_raw_output, default=str)),
                "response_text": repair_response_text,
                "usage": {
                    "input_tokens": repair_result.input_tokens,
                    "output_tokens": repair_result.output_tokens,
                    "cache_read_input_tokens": repair_result.cache_read_tokens,
                    "cache_creation_input_tokens": repair_result.cache_creation_tokens,
                    "stop_reason": repair_result.stop_reason,
                    **_cost_usage_fields(repair_result),
                    **_peak_usage_fields(repair_result),
                },
                "validation": repair_validation,
            }
            if repair_merge_diagnostics is not None:
                validation["repair"]["state_merge_diagnostics"] = (
                    repair_merge_diagnostics
                )
            return validation, repair_raw_output, repair_response_text, repair_usage
        except Exception as e:  # noqa: BLE001 -- failed repair is data
            validation["status"] = "repair_failed"
            validation["repair"] = {
                "status": "failed",
                "error_type": type(e).__name__,
                "error": str(e),
            }
            return validation, raw_output, response_text, repair_usage

    def _run_continuity_curator(
        self,
        *,
        cycle: int,
        record_id: UUID,
        timestamp: datetime,
        prior_state: dict | None,
        raw_output: dict,
        response_text: str,
        state: dict,
    ) -> dict | None:
        if self._continuity_curator is None:
            return None
        curator_record_id = str(uuid4())
        try:
            artifact = self._continuity_curator.curate(
                cycle=cycle,
                record_id=record_id,
                timestamp=timestamp,
                prior_state=prior_state,
                raw_output=json.loads(json.dumps(raw_output, default=str)),
                response_text=response_text,
                state=json.loads(json.dumps(state, default=str)),
            )
            if not isinstance(artifact, dict):
                raise TypeError("continuity curator must return a dict")
            artifact = json.loads(json.dumps(artifact, default=str))
            summary = str(
                artifact.get("summary")
                or artifact.get("carry_forward_summary")
                or ""
            ).strip()
            return {
                "record_type": "continuity_curation",
                "record_id": curator_record_id,
                "status": "success",
                "created_at": utc_now_iso(),
                "source_cycle": cycle,
                "source_record_id": str(record_id),
                "summary": summary,
                "artifact": artifact,
            }
        except Exception as e:  # noqa: BLE001 -- curation failure is data
            return {
                "record_type": "continuity_curation",
                "record_id": curator_record_id,
                "status": "failed",
                "created_at": utc_now_iso(),
                "source_cycle": cycle,
                "source_record_id": str(record_id),
                "error_type": type(e).__name__,
                "error": str(e),
            }

    def _run_protocol_recovery(
        self,
        *,
        cycle: int,
        record_id: UUID,
        timestamp: datetime,
        prior_state: dict | None,
        raw_output: dict,
        response_text: str,
        failure_classification: dict,
    ) -> dict | None:
        if self._protocol_recovery_builder is None:
            return None
        recovery_record_id = str(uuid4())
        try:
            artifact = self._protocol_recovery_builder.recover(
                cycle=cycle,
                record_id=record_id,
                timestamp=timestamp,
                prior_state=prior_state,
                raw_output=json.loads(json.dumps(raw_output, default=str)),
                response_text=response_text,
                failure_classification=json.loads(
                    json.dumps(failure_classification, default=str)
                ),
            )
            if not isinstance(artifact, dict):
                raise TypeError("protocol recovery builder must return a dict")
            artifact = json.loads(json.dumps(artifact, default=str))
            return {
                "record_type": "protocol_recovery",
                "record_id": recovery_record_id,
                "status": "success",
                "created_at": utc_now_iso(),
                "source_cycle": cycle,
                "source_record_id": str(record_id),
                "artifact": artifact,
            }
        except Exception as e:  # noqa: BLE001 -- recovery failure is data
            return {
                "record_type": "protocol_recovery",
                "record_id": recovery_record_id,
                "status": "failed",
                "created_at": utc_now_iso(),
                "source_cycle": cycle,
                "source_record_id": str(record_id),
                "error_type": type(e).__name__,
                "error": str(e),
            }

    def _log_entry(
        self,
        user_message: str,
        system_prompt: str,
        raw_output: dict,
        prior_state: dict | None,
        record_id: UUID,
        usage: dict,
        scheduled_events: list[dict] | None = None,
        quiet_declaration: dict | None = None,
        continuity_curation: dict | None = None,
        failure_classification: dict | None = None,
        protocol_recovery: dict | None = None,
        state_validation: dict | None = None,
        state_merge_diagnostics: dict | None = None,
        interim_text: list[str] | None = None,
        admission: dict | None = None,
        context_policy_invocation: str | None = None,
    ) -> None:
        """Append full record to JSONL log. Captures everything."""
        if not self._log_path:
            return

        # Capture involuntary memory injection
        injected = self._last_injected_memory
        memory_info = (
            {"injected_from_cycle": injected[0]} if injected else None
        )

        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "cycle": self._cycle,
            "record_id": str(record_id),
            "experiment_label": self._experiment_label,
            "model": self._model,
            "launch": self._launch_config,
            "wake_mode": self._wake_mode,
            # Natural mode: assistant text emitted alongside tool calls before
            # the final reply. Durable here; never the response, never state.
            "interim_text": interim_text,
            # Inputs
            "user_message": user_message,
            "system_prompt": system_prompt,
            "prior_state": prior_state,
            # Raw model output (complete, unmodified)
            "raw_output": raw_output,
            "deleted_regions": raw_output.get("deleted_regions", []),
            "response_text": raw_output.get("response", ""),
            # Resulting state after updates
            "state": self._state,
            # Token accounting
            "usage": usage,
            "state_token_estimate": (
                len(json.dumps(self._state)) // 4 if self._state else 0
            ),
            "system_prompt_tokens": len(system_prompt) // 4,
            # Structure metrics — what did the model build?
            "n_top_level_keys": (
                len([k for k in self._state if k != "cycle"])
                if self._state else 0
            ),
            "top_level_keys": (
                sorted(k for k in self._state if k != "cycle")
                if self._state else []
            ),
            # Involuntary memory
            "memory_injection": memory_info,
            # Full tool activity incl. raw results — durable capture, not
            # re-fed into working state (state carries the lean copy).
            "tool_activity_full": self._last_full_activity,
            "scheduled_events": scheduled_events or [],
            "quiet_declaration": quiet_declaration,
        }
        if self._words_recall:
            # Version flag: which side of the words-tools change this cycle
            # is on. Absent (not false) when the option is off.
            record["words_recall"] = True
        if self._last_continuity_curator_context is not None:
            record["curator_context_injection"] = (
                self._last_continuity_curator_context
            )
        if continuity_curation is not None:
            record["continuity_curation"] = continuity_curation
        if failure_classification is not None:
            record["status"] = "failed"
            record["failure_classification"] = failure_classification
        if protocol_recovery is not None:
            record["protocol_recovery"] = protocol_recovery
        if state_validation is not None:
            record["state_validation"] = state_validation
        if state_merge_diagnostics is not None:
            record["state_merge_diagnostics"] = state_merge_diagnostics
        # Written only when there is something to say, so a no-ceiling record
        # stays byte-identical to what it always was — except on a
        # window-aware door, where the key rides on every record (a null there
        # says "this door is window-aware and no invocation was named", which
        # is a different fact from the key's absence).
        if admission is not None:
            record["admission"] = admission
        if context_policy_invocation is not None or self.context_policy.window_aware:
            record["context_policy_invocation"] = context_policy_invocation
        with open(self._log_path, "a") as f:
            f.write(json.dumps(record, default=str) + "\n")

    # --- the substrate's context ceiling ------------------------------------

    def apply_context_limit(self, limit: int, source: str, invocation_id: str) -> None:
        """The one setter for the ceiling a live session runs under.

        The session owns both the policy holder (which the backend
        dereferences on every send) and `_launch_config` (what a resume
        reads), so a ceiling learned mid-life must land in both places at
        once — and in the log — or the next boot inherits a lie.

        The replacement is *built and probed first*, then assigned once. The
        old path assigned a bare ceiling straight through the backend's
        `_context_limit` setter, which discarded the tokenizer, the probe and
        the reasoning-budget capability: `gpu_lease/gate.py` calls this on
        every lease invocation whose ceiling is unvalidated, so a window-aware
        door was demoted to the character-estimate loop on the first
        rediscovery. If the rebuild fails, the previous value is kept: a door
        that already counts exactly keeps counting exactly.
        """
        from hamutay.context_policy import ContextPolicy

        old = self._policy_holder.current
        base_url = getattr(self._backend, "_base_url", None)
        http = getattr(self._backend, "_http", None)
        try:
            new = ContextPolicy.for_launch(
                limit, source, base_url, http=http, model=self._model,
                invocation_id=invocation_id, cached=old.probe,
            )
        except Exception as e:
            print(f"  context policy: kept the previous value; rebuilding failed: {e}")
            return
        # `for_launch` swallows a failed `/props` and returns `for_limit` — the
        # right answer at launch (a door with no tokenizer is still a door),
        # the wrong one here. A rediscovery that came back without the
        # tokenizer would otherwise replace an exactly-counting policy with a
        # bare ceiling on the success path, demoting the door without raising
        # anything. Keep the old value and say so in the log.
        if old.window_aware and not new.window_aware:
            print("  context policy: kept the previous value; the rediscovery "
                  "lost the tokenizer (the door stays window-aware)")
            self.append_substrate_observation(
                context_limit=old.limit, source=source, invocation_id=invocation_id,
                context_policy_kept=True, reason="rediscovery lost the tokenizer",
                window_aware=old.window_aware, tokenizer=old.tokenizer is not None,
                reasoning_budget=old.reasoning_budget,
            )
            return
        self._policy_holder.current = new          # the one assignment
        # A backend with no holder of its own (Anthropic-direct, a test
        # double) still keeps its own ceiling attribute; it never shared this
        # holder, so the assignment above could not have reached it.
        if getattr(self._backend, "_policy_holder", None) is not self._policy_holder \
                and hasattr(self._backend, "_context_limit"):
            self._backend._context_limit = limit
        if self._launch_config is None:
            self._launch_config = {}
        self._launch_config["context_limit"] = limit
        self._launch_config["context_limit_source"] = source
        self._launch_config["context_policy"] = new.as_dict()
        self.append_substrate_observation(
            context_limit=limit, source=source, invocation_id=invocation_id,
            window_aware=new.window_aware, tokenizer=new.tokenizer is not None,
            reasoning_budget=new.reasoning_budget,
        )

    def append_substrate_observation(
        self, *, context_limit, source, invocation_id,
        window_aware=None, tokenizer=None, reasoning_budget=None,
        context_policy_kept=None, reason=None,
    ) -> dict:
        """Append one stateless `substrate_observation` record to the log.

        Deliberately not `_log_entry`: this is an observation about the
        substrate, not a wake. It carries no cycle, no state, no usage — and
        `infer_launch_from_log` skips stateless records, so it can never be
        mistaken for the launch itself.

        The policy-state fields (`window_aware`, `tokenizer`,
        `reasoning_budget`) say what the door can actually do after this
        observation, so the log shows the policy state rather than only the
        number. They ride only on a window-aware door: a door that cannot
        count has nothing to say about its tokenizer, and writing
        `window_aware: false` would widen every non-window-aware door's record
        by three keys for no information. `context_policy_kept` with a
        `reason` marks the one case where the ceiling was learned but
        deliberately not applied. All are optional and omitted when None, so
        an observation written by an older caller is unchanged.
        """
        launch = self._launch_config or {}
        record = {
            "record_type": "substrate_observation",
            "context_limit": context_limit,
            "source": source,
            "invocation_id": invocation_id,
            "base_url": launch.get("base_url"),
            "model": launch.get("model"),
            "provider": launch.get("provider"),
            "at": datetime.now(timezone.utc).isoformat(),
        }
        # The three policy-state keys ride only on a window-aware door's
        # observation. `window_aware=False` is not None, so an `is not None`
        # guard would grow a non-window-aware door's record by three keys —
        # additive drift the spec's byte-identity clause does not declare (M2).
        # `or None` collapses False to absent, which is the honest reading:
        # a door that cannot count has nothing to say about its tokenizer.
        for key, value in (("window_aware", window_aware or None),
                           ("tokenizer", tokenizer if window_aware else None),
                           ("reasoning_budget", reasoning_budget if window_aware else None),
                           ("context_policy_kept", context_policy_kept),
                           ("reason", reason)):
            if value is not None:
                record[key] = value
        if not self._log_path:
            return record
        with open(self._log_path, "a") as f:
            f.write(json.dumps(record, default=str) + "\n")
        return record


def main():
    import argparse

    parser = argparse.ArgumentParser(
        description="Open taste: self-curating state with no prescribed structure"
    )
    parser.add_argument(
        "--model", default=None,
        help=f"Model (new session default: {DEFAULT_MODEL}; on --resume, "
             "inherited from the log unless given)",
    )
    parser.add_argument(
        "--provider", default=None,
        choices=["anthropic", "openrouter", "openai"],
        help=f"API provider (new session default: {DEFAULT_PROVIDER}; on "
             "--resume, inherited from the log unless given)",
    )
    parser.add_argument(
        "--base-url", default=None,
        help="Base URL for OpenAI-compatible endpoint",
    )
    parser.add_argument(
        "--api-key", default=None,
        help="API key (default: from env OPENROUTER_API_KEY or OPENAI_API_KEY)",
    )
    parser.add_argument(
        "--max-tokens",
        default="auto",
        help="Max output tokens per call: integer or 'auto' (default: auto)",
    )
    parser.add_argument(
        "--capabilities-file", default=None,
        help="Optional JSON capability registry for provider/model behavior",
    )
    parser.add_argument(
        "--probe-capability", action="store_true",
        help="Run one cheap compatibility probe before interactive loop",
    )
    parser.add_argument(
        "--openrouter-require-parameters", action="store_true",
        help="Set provider.require_parameters=true for OpenRouter",
    )
    parser.add_argument(
        "--openrouter-provider-order", default="",
        help="Comma-separated OpenRouter provider order",
    )
    parser.add_argument(
        "--openrouter-only-providers", default="",
        help="Comma-separated OpenRouter provider allow-list",
    )
    parser.add_argument(
        "--max-retries", default=3, type=int,
        help="Max transport retries for OpenAI-compatible backends (default: 3)",
    )
    parser.add_argument(
        "--retry-base-delay", default=0.5, type=float,
        help="Base delay in seconds for exponential retry backoff (default: 0.5)",
    )
    parser.add_argument(
        "--label", default=None,
        help="Experiment label for billing/logging (default: taste_open)",
    )
    parser.add_argument("--log-path", default=None, help="JSONL log path")
    parser.add_argument(
        "--resume", default=None,
        help="Resume from a log JSONL — picks up from last state",
    )
    parser.add_argument(
        "--persist", default="arango", nargs="?", const="arango",
        help="Persist tensors to Apacheta (default: arango). Pass a path for DuckDB, or --no-persist to disable.",
    )
    parser.add_argument(
        "--no-persist", action="store_true",
        help="Disable Apacheta persistence (JSONL backup only)",
    )
    parser.add_argument(
        "--memory-prob", default=0.1, type=float,
        help="Base probability of involuntary memory injection (default: 0.1)",
    )
    parser.add_argument(
        "--tools", action=argparse.BooleanOptionalAction, default=None,
        help="Enable tools: read, search_project, clock, edit, and an unscoped "
             "bash (new session default: off; on --resume, inherited from the "
             "log unless --tools/--no-tools is given)",
    )
    parser.add_argument(
        "--wake-mode", choices=["terminal", "natural"], default=None,
        help="Wake shape. terminal: think_and_respond ends the wake. natural: "
             "the final text reply ends the wake and state goes through the "
             "update_state tool (needs --tools and a non-anthropic provider). "
             "New session default: terminal; on --resume, inherited from the "
             "log unless given — changing it prints WAKE SHAPE CHANGE.",
    )
    parser.add_argument(
        "--words-recall", action="store_true",
        help="Offer recall_words and search_words (read what was said, from "
             "this session's own log; needs --tools). Default off, so "
             "experiments stay comparable.",
    )
    parser.add_argument(
        "--curator", action="store_true",
        help="Enable model-backed continuity curator summaries",
    )
    parser.add_argument(
        "--curator-model", default=None,
        help="Model for continuity curator (default: same as --model)",
    )
    parser.add_argument(
        "--curator-summary-chars", default=2400, type=int,
        help="Max curator summary characters to inject (default: 2400)",
    )
    args = parser.parse_args()

    resume = False
    if args.resume is not None:
        args.log_path = args.resume
        resume = True
    elif args.log_path is None:
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        log_dir = Path("experiments") / "taste_open"
        log_dir.mkdir(parents=True, exist_ok=True)
        args.log_path = str(log_dir / f"taste_open_{ts}.jsonl")

    # The substrate comes from the log on resume, not from the human's memory
    # of the last incantation. Explicit flags still win, loudly.
    inherited = infer_launch_from_log(args.log_path) if resume else None
    launch, launch_notes = resolve_launch(
        {
            "model": args.model,
            "provider": args.provider,
            "tools": args.tools,
            "wake_mode": args.wake_mode,
            "base_url": args.base_url,
        },
        inherited,
    )
    args.model, args.provider, args.tools, args.wake_mode = (
        launch["model"], launch["provider"], launch["tools"], launch["wake_mode"],
    )
    args.base_url = launch["base_url"]
    if args.wake_mode == "natural":
        if not args.tools:
            raise SystemExit("--wake-mode natural requires --tools")
        if args.provider == "anthropic":
            raise SystemExit(
                "--wake-mode natural is not implemented on the Anthropic-direct "
                "backend yet; use --provider openrouter"
            )
    if args.words_recall and not args.tools:
        raise SystemExit("--words-recall requires --tools")
    if inherited is not None:
        if args.capabilities_file is None:
            args.capabilities_file = inherited.get("capabilities_file")
        if not args.openrouter_require_parameters and inherited.get(
            "openrouter_require_parameters"
        ):
            args.openrouter_require_parameters = True
    if args.provider == "openrouter":
        # Mirror the heartbeat daemon: the capabilities profile and
        # require_parameters are what keep tool_choice from being silently
        # dropped on OpenRouter. Default them on rather than making the
        # human remember.
        if args.capabilities_file is None and Path(DEFAULT_CAPABILITIES_FILE).exists():
            args.capabilities_file = DEFAULT_CAPABILITIES_FILE
            launch_notes.append(f"Capabilities file defaulted to {DEFAULT_CAPABILITIES_FILE}")
        if not args.openrouter_require_parameters:
            args.openrouter_require_parameters = True
            launch_notes.append("OpenRouter provider.require_parameters defaulted on")
    for note in launch_notes:
        print(("!!! " if note.startswith(LAUNCH_CHANGE_LABELS) else "") + note)
    launch_config = {
        "model": args.model,
        "provider": args.provider,
        "tools": bool(args.tools),
        "capabilities_file": args.capabilities_file,
        "openrouter_require_parameters": bool(args.openrouter_require_parameters),
        "wake_mode": args.wake_mode,
        "base_url": args.base_url,
    }

    experiment_label = args.label or "taste_open"
    try:
        resolved_max_tokens = _resolve_max_tokens(
            model=args.model, provider=args.provider, requested=str(args.max_tokens)
        )
    except ValueError as e:
        raise SystemExit(f"Invalid --max-tokens value: {e}")
    print(
        f"Max output tokens: {resolved_max_tokens} "
        f"(requested={args.max_tokens}, provider={args.provider})"
    )

    capability = CapabilityProfile()
    if args.capabilities_file:
        try:
            with open(args.capabilities_file) as f:
                registry = json.load(f)
            key = f"{args.provider}:{args.model}"
            capability = CapabilityProfile.from_dict(registry.get(key))
            if not capability.supports_tools:
                raise SystemExit(f"Capabilities mark {key} as no-tools; aborting run")
            print(
                f"Capabilities loaded for {key}: "
                f"parallel={capability.supports_parallel_tool_calls}, "
                f"tool_choice={capability.tool_choice_mode}, "
                f"strict={_strict_label(capability.function_strict)}"
            )
        except FileNotFoundError:
            raise SystemExit(f"Capabilities file not found: {args.capabilities_file}")

    # Build backend
    backend: TasteBackend
    if args.provider == "anthropic":
        backend = AnthropicTasteBackend(max_tokens=resolved_max_tokens)
    else:
        if args.provider == "openrouter":
            base_url = args.base_url or "https://openrouter.ai/api/v1"
            api_key = args.api_key or os.environ.get("OPENROUTER_API_KEY", "")
            extra_headers = {
                "X-Title": f"hamutay/{experiment_label}",
                "HTTP-Referer": "https://github.com/fsgeek/hamutay",
            }
        else:  # openai
            base_url = args.base_url or "https://api.openai.com/v1"
            api_key = args.api_key or os.environ.get("OPENAI_API_KEY", "")
            extra_headers = {}

        if not api_key:
            raise SystemExit(
                f"No API key: pass --api-key or set "
                f"{'OPENROUTER_API_KEY' if args.provider == 'openrouter' else 'OPENAI_API_KEY'}"
            )

        backend = OpenAITasteBackend(
            base_url=base_url,
            api_key=api_key,
            max_tokens=resolved_max_tokens,
            extra_headers=extra_headers,
            provider_name=args.provider,
            capability=capability,
            openrouter_require_parameters=args.openrouter_require_parameters,
            openrouter_provider_order=[
                p.strip() for p in args.openrouter_provider_order.split(",") if p.strip()
            ],
            openrouter_only_providers=[
                p.strip() for p in args.openrouter_only_providers.split(",") if p.strip()
            ],
            max_retries=args.max_retries,
            retry_base_delay_s=args.retry_base_delay,
            wake_mode=args.wake_mode,
        )

        if args.probe_capability:
            probe_messages = [{"role": "user", "content": "Return a short greeting."}]
            try:
                _ = backend.call(
                    model=args.model,
                    system="Probe run. Use think_and_respond and set response='probe-ok'.",
                    messages=probe_messages,
                    experiment_label=f"{experiment_label}_probe",
                )
                print("Capability probe: tool-call path OK")
            except Exception as e:
                raise SystemExit(f"Capability probe failed: {e}")

    # Wire Apacheta bridge (default: ArangoDB, opt out with --no-persist)
    bridge = None
    if not args.no_persist and args.persist:
        try:
            from hamutay.apacheta_bridge import ApachetaBridge
            if args.persist == "arango":
                bridge = ApachetaBridge.from_arango(model=args.model)
                print("Persisting to: ArangoDB (via Apacheta)")
            else:
                bridge = ApachetaBridge.from_duckdb(
                    args.persist, model=args.model,
                )
                print(f"Persisting to: {args.persist}")
        except (ImportError, ConnectionError) as e:
            print(f"WARNING: persistence unavailable ({e}); continuing with JSONL only")

    continuity_curator = None
    if args.curator:
        from hamutay.continuity_curator import ModelContinuityCurator

        curator_model = args.curator_model or args.model
        continuity_curator = ModelContinuityCurator(
            backend=backend,
            model=curator_model,
            experiment_label=f"{experiment_label}_continuity_curator",
            max_summary_chars=args.curator_summary_chars,
        )
        print(
            "Continuity curator enabled: "
            f"model={curator_model}, summary_chars={args.curator_summary_chars}"
        )

    session = OpenTasteSession(
        model=args.model,
        backend=backend,
        log_path=args.log_path,
        experiment_label=experiment_label,
        resume=resume,
        bridge=bridge,
        memory_base_probability=args.memory_prob,
        enable_tools=args.tools,
        project_root=Path.cwd(),
        continuity_curator=continuity_curator,
        launch_config=launch_config,
        wake_mode=args.wake_mode,
        words_recall=args.words_recall,
    )

    if resume:
        s = session.state
        keys = sorted(k for k in s if k != "cycle") if s else []
        est = len(json.dumps(s)) // 4 if s else 0
        print(f"Resumed from {args.log_path} at cycle {session.cycle}, "
              f"{len(keys)} keys ({', '.join(keys)}), ~{est:,} tokens")

    print("Open taste — no prescribed structure")
    print(f"Substrate: model={args.model} provider={args.provider} "
          f"tools={'on' if args.tools else 'off'}")
    print(f"Log: {args.log_path}")
    print("Commands: 'quit', 'state', 'keys', 'usage'")
    print()

    from prompt_toolkit import PromptSession
    from prompt_toolkit.history import FileHistory

    history_file = Path("~/.cache/hamutay/taste_open_history").expanduser()
    history_file.parent.mkdir(parents=True, exist_ok=True)
    prompt_session = PromptSession(history=FileHistory(str(history_file)))

    while True:
        try:
            user_input = prompt_session.prompt("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if not user_input:
            continue

        if user_input.lower() == "quit":
            break

        if user_input.lower() == "state":
            s = session.state
            if s is None:
                print("(no state yet)")
            else:
                print(json.dumps(s, indent=2))
            print()
            continue

        if user_input.lower() == "keys":
            s = session.state
            if s is None:
                print("(no state yet)")
            else:
                for k, v in sorted(s.items()):
                    if k == "cycle":
                        continue
                    if isinstance(v, list):
                        print(f"  {k}: [{len(v)} items]")
                    elif isinstance(v, dict):
                        print(f"  {k}: {{{len(v)} keys}}")
                    elif isinstance(v, str) and len(v) > 80:
                        print(f"  {k}: {v[:77]}...")
                    else:
                        print(f"  {k}: {v}")
            print()
            continue

        if user_input.lower() == "usage":
            print(f"Cycle: {session.cycle}")
            if session._last_usage:
                print(f"API last call: "
                      f"in={session._last_usage['input_tokens']:,} "
                      f"out={session._last_usage['output_tokens']:,}")
            if session.state:
                est = len(json.dumps(session.state)) // 4
                print(f"State size: ~{est:,} tokens")
                keys = [k for k in session.state if k != "cycle"]
                print(f"Keys: {', '.join(sorted(keys))}")
            print()
            continue

        try:
            response = session.exchange(user_input)
            u = session._last_usage
            mem = session._last_injected_memory
            status_parts = [f"cycle {session.cycle}"]
            if u:
                status_parts.append(
                    f"in={u['input_tokens']:,} out={u['output_tokens']:,}"
                )
            if mem:
                status_parts.append(f"memory from cycle {mem[0]}")
            print(f"  [{' | '.join(status_parts)}]")
            acts = session._last_tool_activity
            if acts:
                counts: dict[str, int] = {}
                for a in acts:
                    name = a.get("tool", "?") if isinstance(a, dict) else "?"
                    counts[name] = counts.get(name, 0) + 1
                summary = ", ".join(
                    f"{n}×{c}" if c > 1 else n
                    for n, c in sorted(counts.items(), key=lambda kv: -kv[1])
                )
                print(f"  tools: {summary}")
            print(f"\n{response}\n")
        except Exception as e:
            print(f"\nerror: {e}\n")
            import traceback
            traceback.print_exc()

    print(f"\nSession: {session.cycle} cycles")
    print(f"Log: {args.log_path}")


if __name__ == "__main__":
    main()
