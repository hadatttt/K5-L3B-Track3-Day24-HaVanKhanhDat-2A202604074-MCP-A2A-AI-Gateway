"""In-process MCP client tests for the case-review MCP Apps server."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp import Client
from server import UI_URI, build_server  # advanced/case_review/server.py (see conftest.py)

from student_agent import OUTPUT_SCHEMA_VERSION

pytestmark = pytest.mark.anyio

CASE = "L3A_MOCK_013"
LINKED = "ev_MOCK_linkedlinkedlinkedlinked01"
UNLINKED = "ev_MOCK_unlinkedunlinkedunlinked02"


def _event(event_type: str, actor: str, **extra: object) -> dict[str, object]:
    return {"schema_version": "day24-trace-event-v1", "event_id": f"evt_{event_type}_{actor}xx",
            "case_id": CASE, "event_type": event_type,
            "occurred_at": "2026-12-10T09:00:00.000Z", "actor": actor, **extra}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "outputs").mkdir()
    (tmp_path / "traces").mkdir()
    output = {
        "schema_version": OUTPUT_SCHEMA_VERSION, "case_id": CASE,
        "assessment": {"primary_issue": "duplicate_charge", "case_status": "action_required",
                       "confidence": 0.92},
        "affected_entities": {"order_ids": ["o1"], "item_ids": [], "seller_ids": [],
                              "payment_references": ["pay_1", "pay_2"], "shipment_ids": []},
        "root_cause_analysis": {"ranked_causes": [{"cause_code": "DUPLICATE_CAPTURE", "rank": 1}],
                                "responsible_parties": [{"party_type": "payment_provider",
                                                         "party_id": None}]},
        "evidence_refs": [LINKED, UNLINKED],
        "data_conflicts": [],
        "financial_resolution": {"currency": "BRL", "recommended_refund_brl": 126.33,
                                 "refund_lines": [{"reason_code": "DUPLICATE_CAPTURE",
                                                   "amount_brl": 126.33, "entity_id": "pay_2"}]},
        "resolution_actions": ["REFUND_DUPLICATE_CAPTURE"],
    }
    (tmp_path / "outputs" / f"{CASE}.json").write_text(json.dumps(output), encoding="utf-8")
    events = [
        _event("case_received", "coordinator"),
        _event("task_assigned", "coordinator", target="payment-agent",
               decision_code="CHECK_PAYMENTS"),
        _event("tool_result_consumed", "payment-agent", tool_name="get_payments",
               evidence_refs=[LINKED]),
        _event("handoff", "payment-agent", target="coordinator", decision_code="PAYMENTS_READY"),
        _event("verification_completed", "verifier", decision_code="PASS"),
        _event("case_finalized", "coordinator"),
    ]
    (tmp_path / "traces" / "trace.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return tmp_path


async def test_tools_declare_ui_and_visibility(root: Path) -> None:
    async with Client(build_server(root)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert tools["review_case"].meta["ui"]["resourceUri"] == UI_URI
    assert tools["flag_case"].meta["ui"]["visibility"] == ["app"]
    assert {"list_cases", "list_flagged"} <= set(tools)


async def test_ui_resource_mime(root: Path) -> None:
    async with Client(build_server(root)) as client:
        resource = await client.read_resource(UI_URI)
    content = resource.contents[0]
    assert content.mime_type == "text/html;profile=mcp-app"
    assert "ui/initialize" in content.text and "innerHTML" not in content.text


async def test_review_case_detects_unlinked_ref(root: Path) -> None:
    async with Client(build_server(root)) as client:
        result = await client.call_tool("review_case", {"case_id": CASE})
    review = result.structured_content
    assert not result.is_error
    assert result.content[0].text.startswith(CASE)  # text fallback for hosts without Apps
    assert review["unlinked_refs"] == [UNLINKED]
    by_ref = {e["evidence_ref"]: e["consumed_by"] for e in review["evidence"]}
    assert by_ref[LINKED] == ["payment-agent"] and by_ref[UNLINKED] == ["unlinked"]
    assert [t["event_type"] for t in review["timeline"]][0] == "case_received"


@pytest.mark.parametrize("bad", ["../secrets", "..\\secrets", "l3a_mock_001", "A"])
async def test_case_id_traversal_rejected(root: Path, bad: str) -> None:
    async with Client(build_server(root)) as client:
        review = await client.call_tool("review_case", {"case_id": bad})
        flag = await client.call_tool("flag_case", {"case_id": bad, "reason_code": "NEEDS_REVIEW"})
    assert review.is_error and flag.is_error
    assert not (root / "review" / "flags.jsonl").exists()


async def test_flag_case_idempotent_and_outputs_untouched(root: Path) -> None:
    before = (root / "outputs" / f"{CASE}.json").read_bytes()
    async with Client(build_server(root)) as client:
        args = {"case_id": CASE, "reason_code": "WRONG_REFUND"}
        first = await client.call_tool("flag_case", args)
        second = await client.call_tool("flag_case", args)
        bad = await client.call_tool("flag_case", {"case_id": CASE, "reason_code": "bad code"})
        flagged = await client.call_tool("list_flagged", {})
    assert json.loads(first.content[0].text)["created"] is True
    assert json.loads(second.content[0].text)["created"] is False
    assert bad.is_error
    lines = (root / "review" / "flags.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert len(json.loads(flagged.content[0].text)["flags"]) == 1
    assert (root / "outputs" / f"{CASE}.json").read_bytes() == before
