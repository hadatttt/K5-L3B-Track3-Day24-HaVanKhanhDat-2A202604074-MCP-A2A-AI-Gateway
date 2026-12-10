"""AG-UI backend: stream a live ``solve_case`` investigation, then answer follow-up questions.

POST /agent with a ``RunAgentInput``. The latest user message (or ``forwardedProps.case_id``)
decides the run type:

- a case id such as ``L3A_MOCK_021`` -> investigation: runs the real ``solve_case`` through
  observing wrappers and streams TOOL_CALL_*, STEP_*, STATE_DELTA and a summary message;
- anything else -> chat: answered only from the output already produced in the same thread.

``solve_case`` is not modified: the gateway and the trace writer are wrapped instead.

    day24 mock-server --fault-rate 0.05        # terminal 1
    python advanced/agui/agui_app.py           # terminal 2, then open http://127.0.0.1:8766
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any

from ag_ui.core import (
    BaseEvent,
    EventType,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from ag_ui.encoder import EventEncoder
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, StreamingResponse
from starlette.routing import Route

from student_agent.cases import CASE_ID_PATTERN, load_case_set
from student_agent.contracts import Contracts
from student_agent.fallback import emit_fallback_trace, insufficient_evidence_output
from student_agent.resilience import GatewayError, ResilientGateway, ToolOutcome
from student_agent.trace import TraceWriter

Solver = Callable[[dict[str, Any], Any, Any], Awaitable[dict[str, Any]]]
GatewayFactory = Callable[[], AbstractAsyncContextManager[ResilientGateway]]
CASE_IN_TEXT = re.compile(r"\b([A-Z0-9][A-Z0-9_-]{2,63}_\d{3})\b")
_DONE = object()


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


# ---------------------------------------------------------------------------------------------
# Observing wrappers around the real gateway and trace writer
# ---------------------------------------------------------------------------------------------


class ObservingGateway:
    """Same ``call``/``try_call`` interface as ResilientGateway; reports every MCP call."""

    def __init__(self, inner: ResilientGateway, queue: asyncio.Queue[Any]) -> None:
        self._inner = inner
        self._queue = queue
        self.stats = inner.stats

    async def list_tools(self) -> list[str]:
        return await self._inner.list_tools()

    def forget_case(self, case_id: str) -> None:
        self._inner.forget_case(case_id)

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        call_id = _id("tc")
        put = self._queue.put_nowait
        put(ToolCallStartEvent(tool_call_id=call_id, tool_call_name=tool_name))
        put(ToolCallArgsEvent(tool_call_id=call_id,
                              delta=json.dumps({"case_id": case_id, **arguments})))
        put(ToolCallEndEvent(tool_call_id=call_id))
        retries_before = self._inner.stats.retries
        try:
            evidence = await self._inner.call(tool_name, case_id=case_id, **arguments)
        except GatewayError as exc:
            summary = {"ok": False, "error_kind": str(exc.kind), "attempts": exc.attempts,
                       "retries": self._inner.stats.retries - retries_before}
            self._result(call_id, tool_name, summary)
            raise
        data = evidence.get("data") or {}
        # Only a summary goes to the browser, never the evidence data itself.
        summary = {"ok": True, "evidence_ref": evidence.get("evidence_ref"),
                   "domain": evidence.get("domain"), "found": data.get("found", True) is not False,
                   "retries": self._inner.stats.retries - retries_before}
        self._result(call_id, tool_name, summary)
        return evidence

    async def try_call(self, tool_name: str, *, case_id: str, **arguments: str) -> ToolOutcome:
        try:
            evidence = await self.call(tool_name, case_id=case_id, **arguments)
        except GatewayError as exc:
            return ToolOutcome(False, None, exc.kind, str(exc), exc.idempotency_key)
        return ToolOutcome(True, evidence, None, None, "")

    def _result(self, call_id: str, tool_name: str, summary: dict[str, Any]) -> None:
        self._queue.put_nowait(ToolCallResultEvent(
            message_id=_id("msg"), tool_call_id=call_id, role="tool",
            content=json.dumps(summary)))
        self._queue.put_nowait(StateDeltaEvent(delta=[{
            "op": "add", "path": "/tool_calls/-",
            "value": {"tool_call_id": call_id, "tool": tool_name, **summary}}]))


class ObservingTrace:
    """Writes the trace as usual, then mirrors each event as STEP_* and STATE_DELTA."""

    def __init__(self, inner: TraceWriter, queue: asyncio.Queue[Any]) -> None:
        self._inner = inner
        self._queue = queue
        self.open_steps: dict[str, str] = {}  # agent -> running step name

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self._inner.emit(**kwargs)
        put = self._queue.put_nowait
        kind, actor, target = event["event_type"], event["actor"], event.get("target")
        if kind == "task_assigned" and target:
            self.close(target)  # one running step per agent
            step = f"{target}:{event.get('decision_code') or 'TASK'}"
            self.open_steps[target] = step
            put(StepStartedEvent(step_name=step))
        elif kind == "handoff" and actor in self.open_steps:
            self.close(actor)
        put(StateDeltaEvent(delta=[{"op": "add", "path": "/timeline/-", "value": {
            key: event.get(key) for key in
            ("occurred_at", "actor", "event_type", "target", "decision_code", "tool_name")}}]))
        return event

    def close(self, agent: str) -> None:
        step = self.open_steps.pop(agent, None)
        if step:
            self._queue.put_nowait(StepFinishedEvent(step_name=step))

    def close_all(self) -> None:
        for agent in list(self.open_steps):
            self.close(agent)


# ---------------------------------------------------------------------------------------------
# Chat: answers only from the stored output
# ---------------------------------------------------------------------------------------------


def answer_from_output(question: str, output: dict[str, Any] | None) -> str:
    if not output:
        return "No investigation in this thread yet. Send a case id (e.g. L3A_MOCK_021) first."
    q = question.lower()
    a = output["assessment"]
    fin = output["financial_resolution"]
    parties = output["root_cause_analysis"]["responsible_parties"]
    if any(w in q for w in ("refund", "hoàn", "bao nhiêu", "how much", "money", "tiền")):
        lines = "; ".join(f"{line['reason_code']} {line['amount_brl']:.2f} BRL -> "
                          f"{line['entity_id']}" for line in fin["refund_lines"])
        return (f"Recommended refund for {output['case_id']}: "
                f"{fin['recommended_refund_brl']:.2f} BRL" + (f" ({lines})." if lines else "."))
    if any(w in q for w in ("responsib", "chịu trách nhiệm", "who", "ai ", "lỗi của ai")):
        if not parties:
            return f"No responsible party: case status is {a['case_status']}."
        return "Responsible: " + ", ".join(
            p["party_type"] + (f" ({p['party_id']})" if p["party_id"] else "") for p in parties)
    if any(w in q for w in ("evidence", "bằng chứng", "ref", "chứng cứ")):
        refs = output["evidence_refs"]
        return f"{len(refs)} evidence refs: " + ", ".join(refs)
    if any(w in q for w in ("conflict", "xung đột", "lệch")):
        conflicts = output["data_conflicts"]
        if not conflicts:
            return "No data conflict between sources."
        return "; ".join(f"{c['field']}: {' vs '.join(c['sources'])}, used {c['selected_source']}"
                         for c in conflicts)
    return (f"{output['case_id']}: {a['primary_issue']} ({a['case_status']}, confidence "
            f"{a['confidence']}), refund {fin['recommended_refund_brl']:.2f} BRL, actions "
            f"{', '.join(output['resolution_actions']) or 'none'}.")


def _text_message(text: str) -> list[BaseEvent]:
    message_id = _id("msg")
    chunks = [text[i:i + 40] for i in range(0, len(text), 40)] or [" "]
    return [TextMessageStartEvent(message_id=message_id, role="assistant"),
            *[TextMessageContentEvent(message_id=message_id, delta=c) for c in chunks],
            TextMessageEndEvent(message_id=message_id)]


# ---------------------------------------------------------------------------------------------
# Agent runner
# ---------------------------------------------------------------------------------------------


class InvestigationAgent:
    def __init__(self, *, cases: Callable[[str], dict[str, Any]], solver: Solver,
                 gateway_factory: GatewayFactory, trace_writer: TraceWriter) -> None:
        self._cases = cases
        self._solver = solver
        self._gateway_factory = gateway_factory
        self._trace_writer = trace_writer
        self.threads: dict[str, dict[str, Any]] = {}  # thread_id -> last output

    async def run(self, run_input: RunAgentInput) -> AsyncIterator[BaseEvent]:
        thread, run = run_input.thread_id, run_input.run_id
        yield RunStartedEvent(thread_id=thread, run_id=run)
        text = ""
        for message in reversed(run_input.messages):
            if getattr(message, "role", None) == "user":
                text = message.content if isinstance(message.content, str) else ""
                break
        props = run_input.forwarded_props or {}
        case_id = props.get("case_id") if isinstance(props, dict) else None
        if not case_id:
            match = CASE_IN_TEXT.search(text)
            case_id = match.group(1) if match else None
        try:
            if case_id:
                async for event in self._investigate(thread, case_id):
                    yield event
            else:
                for event in _text_message(answer_from_output(text, self.threads.get(thread))):
                    yield event
        except Exception as exc:  # any failure ends the stream with RUN_ERROR, nothing after
            yield RunErrorEvent(message=f"{type(exc).__name__}: {exc}"[:500],
                                code=type(exc).__name__)
            return
        yield RunFinishedEvent(thread_id=thread, run_id=run)

    async def _investigate(self, thread: str, case_id: str) -> AsyncIterator[BaseEvent]:
        if not CASE_ID_PATTERN.fullmatch(case_id):
            raise ValueError(f"invalid case_id {case_id!r}")
        case = self._cases(case_id)
        yield StateSnapshotEvent(snapshot={"status": "running", "case_id": case_id,
                                           "timeline": [], "tool_calls": [], "output": None})
        queue: asyncio.Queue[Any] = asyncio.Queue()
        trace = ObservingTrace(self._trace_writer, queue)

        async def work() -> dict[str, Any]:
            async with self._gateway_factory() as inner:
                gateway = ObservingGateway(inner, queue)
                trace.emit(case_id=case_id, event_type="case_received", actor="coordinator")
                try:
                    output = await self._solver(case, gateway, trace)
                except GatewayError as exc:  # same policy as the CLI: degrade, never guess
                    output = insufficient_evidence_output(case_id, reason=f"TOOL_{exc.kind}")
                    emit_fallback_trace(trace, case_id, f"TOOL_{exc.kind}")
                finally:
                    gateway.forget_case(case_id)
                    trace.close_all()  # STEP_FINISHED for open steps, even before RUN_ERROR
                trace.emit(case_id=case_id, event_type="case_finalized", actor="coordinator")
                return output

        task = asyncio.create_task(work())
        task.add_done_callback(lambda _: queue.put_nowait(_DONE))
        try:
            while True:
                item = await queue.get()
                if item is _DONE:
                    break
                yield item
            output = task.result()  # re-raises solver errors -> RUN_ERROR
        finally:
            if not task.done():  # client went away: stop the investigation
                task.cancel()
        self.threads[thread] = output
        yield StateDeltaEvent(delta=[{"op": "replace", "path": "/output", "value": output},
                                     {"op": "replace", "path": "/status", "value": "done"}])
        for event in _text_message("Investigation done. " + answer_from_output("", output)):
            yield event


# ---------------------------------------------------------------------------------------------
# HTTP app
# ---------------------------------------------------------------------------------------------


def build_app(agent: InvestigationAgent) -> Starlette:
    encoder = EventEncoder()

    async def index(_: Request) -> FileResponse:
        return FileResponse(Path(__file__).with_name("index.html"))

    async def run_agent(request: Request) -> StreamingResponse:
        run_input = RunAgentInput.model_validate(await request.json())

        async def stream() -> AsyncIterator[str]:
            async for event in agent.run(run_input):
                yield encoder.encode(event)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache"})

    return Starlette(routes=[Route("/", index), Route("/agent", run_agent, methods=["POST"])])


def build_live_agent(root: Path) -> InvestigationAgent:
    from student_agent.config import Settings
    from student_agent.mcp_gateway import connect_gateway
    from student_agent.workflow import solve_case

    settings = Settings.load(root)
    contracts = Contracts(root / "contracts" / "schemas")
    case_set = load_case_set(root)

    @asynccontextmanager
    async def gateway_factory() -> AsyncIterator[ResilientGateway]:
        async with connect_gateway(settings.mcp_endpoint, settings.team_api_key,
                                   contracts) as raw:
            yield ResilientGateway(raw)

    def cases(case_id: str) -> dict[str, Any]:
        if case_id not in case_set.cases:
            raise KeyError(f"unknown case {case_id}")
        return case_set.cases[case_id]

    # Demo trace goes to its own file, never into traces/trace.jsonl of the submission.
    trace = TraceWriter(root / "traces" / "agui-trace.jsonl", contracts)
    return InvestigationAgent(cases=cases, solver=solve_case,
                              gateway_factory=gateway_factory, trace_writer=trace)


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    root = Path(args.root).resolve()
    uvicorn.run(build_app(build_live_agent(root)), host="127.0.0.1", port=args.port)


__all__ = ["EventType", "InvestigationAgent", "ObservingGateway", "ObservingTrace",
           "answer_from_output", "build_app"]

if __name__ == "__main__":
    main()
