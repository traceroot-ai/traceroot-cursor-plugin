"""Build the backdated span tree for one Cursor turn.

Tree:
  AGENT "Cursor Turn"        input = user prompt, output = final answer
    LLM  <model>             one per assistant line in the transcript
      TOOL <tool_name>       one per tool_use block, nested under its LLM step

The transcript gives the structure. Timing and tool results come from hook
events recorded while the turn ran:
  beforeSubmitPrompt  -> turn start
  postToolUse(Failure)-> tool end (= hook time), start = end - duration, output, error
  afterAgentResponse  -> final answer time
  stop                -> turn end

Cursor exposes no token usage, so LLM spans carry no token attributes.
Sending zeros would look like real, free calls.
"""

from __future__ import annotations

import json

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from .text import TOOL_EVENTS, canonical_input, input_hash, middle_truncate

SDK_NAME = "traceroot-cursor-plugin"
SDK_VERSION = "0.1.0"  # keep in sync with .cursor-plugin/plugin.json

OI: dict[str, str] = {
    "KIND": "openinference.span.kind",
    "INPUT": "input.value",
    "OUTPUT": "output.value",
    "MODEL": "llm.model_name",
    "GEN_MODEL": "gen_ai.response.model",
    "TOOL_NAME": "tool.name",
    "GEN_TOOL": "gen_ai.tool.name",
    "TOOL_CALL_ID": "gen_ai.tool.call.id",
    "SESSION": "session.id",
    "GIT_REPO": "traceroot.git.repo",
    "GIT_REF": "traceroot.git.ref",
}


def _stamp_sdk(span) -> None:
    # Tells the backend which client sent the span.
    span.set_attribute("traceroot.sdk.name", SDK_NAME)
    span.set_attribute("traceroot.sdk.version", SDK_VERSION)


def _same_input(event: dict, call_input) -> bool:
    if call_input is None:
        return False  # a missing input proves nothing
    if event.get("tool_input_hash"):
        return event["tool_input_hash"] == input_hash(call_input)
    a = event.get("tool_input")
    if a is None:
        return False
    return a == call_input or canonical_input(a) == canonical_input(call_input)


def match_tool_events(turn, tool_events: list[dict]) -> dict:
    """Map (step_index, call_index) -> hook event.

    Transcript tool calls carry no id. First every call takes, in order, the
    first unused event with the same input. Then a call still unpaired takes an
    event by tool name, but only when it is the one unpaired call and that is
    the one unused event with that name. If counts then line up, the rest pair
    by position. Events are sorted by end time, which is not call order for
    tools that ran in parallel, so two same-name calls are never paired by name
    or position: a span with no output beats a span with another call's output.
    """
    events = sorted(tool_events, key=lambda e: int(e.get("ts_ns") or 0))
    used: set[int] = set()
    calls = [(si, ci, c) for si, s in enumerate(turn.steps) for ci, c in enumerate(s.tool_calls)]
    out: dict = {}

    for si, ci, c in calls:
        for i, e in enumerate(events):
            if i not in used and _same_input(e, c.get("input")):
                used.add(i)
                out[(si, ci)] = e
                break

    unpaired = [(si, ci, c) for si, ci, c in calls if (si, ci) not in out]
    for si, ci, c in unpaired:
        name = c.get("name")
        same_events = [
            i for i, ev in enumerate(events) if i not in used and ev.get("tool_name") == name
        ]
        same_calls = [k for k in unpaired if k[2].get("name") == name]
        if len(same_events) == 1 and len(same_calls) == 1:
            used.add(same_events[0])
            out[(si, ci)] = events[same_events[0]]

    leftovers = [(si, ci) for si, ci, _ in unpaired if (si, ci) not in out]
    remaining = [e for i, e in enumerate(events) if i not in used]
    names = [turn.steps[si].tool_calls[ci].get("name") for si, ci in leftovers]
    if leftovers and len(leftovers) == len(remaining) and len(set(names)) == len(names):
        for key, e in zip(leftovers, remaining):
            out[key] = e
    return out


def _tool_times(e: dict | None, floor_ns: int) -> tuple[int, int] | None:
    if not e:
        return None
    end = max(int(e.get("ts_ns") or floor_ns), floor_ns)
    try:
        dur_ns = int(float(e.get("duration") or 0) * 1_000_000)
    except (TypeError, ValueError):
        dur_ns = 0
    return max(end - dur_ns, floor_ns), end


def build_turn_spans(
    tracer,
    turn,
    events: list[dict],
    session_id: str,
    git: tuple,
    model: str,
    status: str,
    stop_ns: int,
    max_chars: int,
) -> None:
    repo, ref = git
    by_name: dict[str, list[dict]] = {}
    for e in events:
        by_name.setdefault(e.get("event") or "", []).append(e)

    prompt_ev = (by_name.get("beforeSubmitPrompt") or [None])[0]
    response_ev = (by_name.get("afterAgentResponse") or [None])[-1]
    tool_events = [e for name in TOOL_EVENTS for e in by_name.get(name, [])]
    matches = match_tool_events(turn, tool_events)

    # Turn start: prompt hook time, else the earliest thing we know about.
    candidates = [int(e["ts_ns"]) for e in events if e.get("ts_ns")]
    start_ns = (
        int(prompt_ev["ts_ns"])
        if prompt_ev and prompt_ev.get("ts_ns")
        else min(candidates + [stop_ns])
    )
    for e in tool_events:  # a tool cannot start before the turn
        if not e.get("ts_ns"):
            continue  # no time known; 0 would move the turn to 1970
        t = _tool_times(e, 0)
        if t:
            start_ns = min(start_ns, t[0])
    final_ns = max(
        int(response_ev["ts_ns"]) if response_ev and response_ev.get("ts_ns") else stop_ns, start_ns
    )
    end_ns = max(stop_ns, final_ns, start_ns)

    user_text = turn.user_text or (prompt_ev or {}).get("prompt") or ""
    final_text = (
        next((s.text for s in reversed(turn.steps) if s.text), "")
        or (response_ev or {}).get("text")
        or ""
    )

    root_attrs = {
        OI["KIND"]: "AGENT",
        OI["SESSION"]: session_id,
        OI["INPUT"]: middle_truncate(user_text, max_chars),
        "tag.cursor": True,
        "cursor.turn.status": status or "unknown",
    }
    if repo:
        root_attrs[OI["GIT_REPO"]] = repo
    if ref:
        root_attrs[OI["GIT_REF"]] = ref
    root = tracer.start_span("Cursor Turn", start_time=start_ns, attributes=root_attrs)
    _stamp_sdk(root)
    root_ctx = trace.set_span_in_context(root)

    model_name = model or "cursor-agent"
    boundary = start_ns
    carried: list | None = None  # None = first step, input is the user prompt
    n = len(turn.steps)

    for si, step in enumerate(turn.steps):
        tool_times = [
            _tool_times(matches.get((si, ci)), boundary) for ci in range(len(step.tool_calls))
        ]
        known = [t for t in tool_times if t]
        llm_start = boundary
        if known:
            llm_end = min(t[0] for t in known)  # the model finished before its first tool ran
        elif si == n - 1:
            llm_end = final_ns
        else:
            llm_end = llm_start

        if carried is None:
            input_delta = {"role": "user", "content": user_text}
        elif carried:
            input_delta = {"role": "tool", "tool_results": carried}
        else:
            input_delta = None

        output = (
            json.dumps(
                {
                    "role": "assistant",
                    "content": step.text,
                    "tool_calls": [
                        {"name": c["name"], "input": c.get("input")} for c in step.tool_calls
                    ],
                },
                default=str,
            )
            if step.tool_calls
            else step.text
        )
        llm_attrs = {
            OI["KIND"]: "LLM",
            OI["SESSION"]: session_id,
            OI["MODEL"]: model_name,
            OI["GEN_MODEL"]: model_name,
            OI["OUTPUT"]: middle_truncate(output, max_chars),
        }
        if input_delta is not None:
            llm_attrs[OI["INPUT"]] = middle_truncate(
                json.dumps(input_delta, default=str), max_chars
            )

        llm_span = tracer.start_span(
            model_name, start_time=llm_start, context=root_ctx, attributes=llm_attrs
        )
        _stamp_sdk(llm_span)
        llm_ctx = trace.set_span_in_context(llm_span)

        results = []
        child_ends = [llm_end]
        for ci, call in enumerate(step.tool_calls):
            ev = matches.get((si, ci))
            t_start, t_end = tool_times[ci] or (llm_end, llm_end)
            tool_id = str((ev or {}).get("tool_use_id") or "")
            output_str = (ev or {}).get("tool_output")
            if (ev or {}).get("event") == "postToolUseFailure":
                output_str = (
                    output_str or (ev or {}).get("error_message") or (ev or {}).get("error")
                )
            output_str = middle_truncate(output_str, max_chars)
            tool_attrs = {
                OI["KIND"]: "TOOL",
                OI["SESSION"]: session_id,
                OI["TOOL_NAME"]: call["name"],
                OI["GEN_TOOL"]: call["name"],
                # middle_truncate keeps a string as is; ApplyPatch input is patch text.
                OI["INPUT"]: middle_truncate(call.get("input"), max_chars),
                OI["OUTPUT"]: output_str,
            }
            if tool_id:
                tool_attrs[OI["TOOL_CALL_ID"]] = tool_id
            tool_span = tracer.start_span(
                call["name"], start_time=t_start, context=llm_ctx, attributes=tool_attrs
            )
            _stamp_sdk(tool_span)
            if (ev or {}).get("event") == "postToolUseFailure":
                # failure_type is timeout, error or permission_denied (Cursor hooks docs).
                reason = middle_truncate(output_str, 200)
                if ev.get("failure_type"):
                    reason = f"{ev['failure_type']}: {reason}"
                tool_span.set_status(Status(StatusCode.ERROR, reason))
            tool_span.end(end_time=t_end)
            child_ends.append(t_end)
            results.append({"tool_call_id": tool_id, "content": output_str})

        llm_span.end(end_time=max(child_ends))
        boundary = max(child_ends)
        carried = results

    end_ns = max(end_ns, boundary)
    if final_text:
        root.set_attribute(OI["OUTPUT"], middle_truncate(final_text, max_chars))
    if status == "error":
        root.set_status(Status(StatusCode.ERROR, "Cursor turn ended with status=error"))
    root.end(end_time=end_ns)
