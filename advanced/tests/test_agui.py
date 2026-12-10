"""AG-UI stream tests: event ordering, state reconstruction, chat, RUN_ERROR.

The real ``solve_case`` runs against an in-memory evidence source (no server needed). One
``get_payments`` call fails with a 503 first, so the stream must show a retried tool call.
"""

from __future__ import annotations

import copy
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from ag_ui.core import RunAgentInput, UserMessage
from ag_ui.encoder import EventEncoder
from agui_app import InvestigationAgent  # advanced/agui/agui_app.py (see conftest.py)

from student_agent.contracts import Contracts
from student_agent.resilience import ResilientGateway
from student_agent.trace import TraceWriter
from student_agent.workflow import solve_case

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parents[2]
CASE_ID = "L3A_MOCK_013"
ORDER = "0123456789abcdef0123456789abcdef"
CASE = {"case_id": CASE_ID, "channel": "chat", "received_at": "2018-01-20T10:00:00Z",
        "customer_id": "c1", "referenced_order_ids": [ORDER],
        "customer_message": f"I see the same charge twice for order {ORDER}."}
DATA = {
    "get_order": {"order_id": ORDER, "order_status": "delivered"},
    "get_order_items": {"order_id": ORDER, "found": True, "items": [
        {"item_id": f"{ORDER}#1", "seller_id": "s1", "price": 100.0, "freight_value": 26.33,
         "shipping_limit_date": "2018-01-04 02:29:25"}]},
    "get_payments": {"order_id": ORDER, "found": True, "payments": [
        {"payment_reference": "pay_a", "authorization_id": "auth_1", "payment_sequential": 1,
         "payment_value": 126.33, "status": "captured"},
        {"payment_reference": "pay_b", "authorization_id": "auth_1", "payment_sequential": 2,
         "payment_value": 126.33, "status": "captured"}]},
    "get_policy": {"topic": "payments", "duplicate_capture": "refund the duplicate capture"},
}
REQUIRED_WORKFLOW = {"case_received", "task_assigned", "handoff", "verification_completed",
                     "case_finalized"}


class FakeSource:
    def __init__(self) -> None:
        self.calls = 0
        self.failed_once = False

    async def list_tools(self) -> list[str]:
        return sorted(DATA)

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        self.calls += 1
        if tool_name == "get_payments" and not self.failed_once:
            self.failed_once = True
            raise RuntimeError("MCP tool get_payments failed: 503 service unavailable, try again")
        return {"evidence_ref": f"ev_MOCK_test{self.calls:04d}{tool_name}xxxxxxxxxx",
                "domain": tool_name.removeprefix("get_"), "data": copy.deepcopy(DATA[tool_name])}


def make_agent(tmp_path: Path, solver: Any = solve_case) -> InvestigationAgent:
    async def no_sleep(_: float) -> None:
        return None

    @asynccontextmanager
    async def factory() -> AsyncIterator[ResilientGateway]:
        yield ResilientGateway(FakeSource(), sleep=no_sleep)

    trace = TraceWriter(tmp_path / "agui-trace.jsonl", Contracts(ROOT / "contracts" / "schemas"))
    return InvestigationAgent(cases=lambda cid: CASE, solver=solver,
                              gateway_factory=factory, trace_writer=trace)


def run_input(thread: str, text: str, run: str = "run_1") -> RunAgentInput:
    return RunAgentInput(thread_id=thread, run_id=run, state={}, tools=[], context=[],
                         forwarded_props={}, messages=[UserMessage(id=run, content=text)])


async def collect(agent: InvestigationAgent, data: RunAgentInput) -> list[dict[str, Any]]:
    encoder = EventEncoder()
    events = []
    async for event in agent.run(data):
        frame = encoder.encode(event)  # exactly what the SSE endpoint sends
        assert frame.startswith("data: ") and frame.endswith("\n\n")
        events.append(json.loads(frame[len("data: "):]))
    return events


def apply_patch(doc: Any, ops: list[dict[str, Any]]) -> Any:
    for op in ops:
        parts = op["path"].split("/")[1:]
        parent = doc
        for part in parts[:-1]:
            parent = parent[int(part)] if isinstance(parent, list) else parent[part]
        key = parts[-1]
        if isinstance(parent, list) and op["op"] == "add":
            parent.append(op["value"]) if key == "-" else parent.insert(int(key), op["value"])
        else:
            parent[key] = op["value"]
    return doc


def check_order_rules(events: list[dict[str, Any]]) -> None:
    types = [e["type"] for e in events]
    assert types[0] == "RUN_STARTED"
    assert types[-1] in {"RUN_FINISHED", "RUN_ERROR"}
    assert types.count("RUN_FINISHED") + types.count("RUN_ERROR") == 1
    text_open: set[str] = set()
    tool_phase: dict[str, list[str]] = {}
    open_steps: list[str] = []
    for e in events:
        t = e["type"]
        if t == "TEXT_MESSAGE_START":
            text_open.add(e["messageId"])
        elif t == "TEXT_MESSAGE_CONTENT":
            assert e["messageId"] in text_open
        elif t == "TEXT_MESSAGE_END":
            text_open.remove(e["messageId"])
        elif t.startswith("TOOL_CALL_"):
            tool_phase.setdefault(e["toolCallId"], []).append(t.removeprefix("TOOL_CALL_"))
        elif t == "STEP_STARTED":
            open_steps.append(e["stepName"])
        elif t == "STEP_FINISHED":
            open_steps.remove(e["stepName"])
    assert not text_open and not open_steps
    assert all(p == ["START", "ARGS", "END", "RESULT"] for p in tool_phase.values()), tool_phase


async def test_investigation_stream_order_and_retry(tmp_path: Path) -> None:
    events = await collect(make_agent(tmp_path), run_input("t1", f"Investigate {CASE_ID}"))
    check_order_rules(events)
    assert events[-1]["type"] == "RUN_FINISHED"
    results = [json.loads(e["content"]) for e in events if e["type"] == "TOOL_CALL_RESULT"]
    assert any(r["retries"] == 1 and r["ok"] for r in results)  # 503 retried, still completed
    assert all(set(r) <= {"ok", "evidence_ref", "domain", "found", "retries"} for r in results)
    assert (tmp_path / "agui-trace.jsonl").is_file()


async def test_state_reconstruction(tmp_path: Path) -> None:
    events = await collect(make_agent(tmp_path), run_input("t1", f"Investigate {CASE_ID}"))
    state: Any = None
    for e in events:
        if e["type"] == "STATE_SNAPSHOT":
            state = copy.deepcopy(e["snapshot"])
        elif e["type"] == "STATE_DELTA":
            state = apply_patch(state, e["delta"])
    assert state["status"] == "done"
    assert state["output"]["case_id"] == CASE_ID
    assert state["output"]["assessment"]["primary_issue"] == "duplicate_charge"
    assert {t["event_type"] for t in state["timeline"]} >= REQUIRED_WORKFLOW


async def test_follow_up_answered_from_output(tmp_path: Path) -> None:
    agent = make_agent(tmp_path)
    await collect(agent, run_input("t1", f"Investigate {CASE_ID}"))
    events = await collect(agent, run_input("t1", "hoàn bao nhiêu?", run="run_2"))
    check_order_rules(events)
    text = "".join(e["delta"] for e in events if e["type"] == "TEXT_MESSAGE_CONTENT")
    assert "126.33 BRL" in text and "pay_b" in text
    other = await collect(agent, run_input("t2", "hoàn bao nhiêu?", run="run_3"))
    assert "No investigation" in "".join(
        e["delta"] for e in other if e["type"] == "TEXT_MESSAGE_CONTENT")


@pytest.mark.parametrize("error", [NotImplementedError("Implement solve_case"),
                                   ValueError("broken")])
async def test_solver_error_ends_with_run_error(tmp_path: Path, error: Exception) -> None:
    async def broken(case: Any, gateway: Any, trace: Any) -> dict[str, Any]:
        await gateway.call("get_order", case_id=CASE_ID, order_id=ORDER)
        raise error

    events = await collect(make_agent(tmp_path, broken), run_input("t1", f"Run {CASE_ID}"))
    check_order_rules(events)
    assert events[-1]["type"] == "RUN_ERROR"
    assert type(error).__name__ in events[-1]["message"]
