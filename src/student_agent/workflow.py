"""Multi-agent workflow for the Day 24 complaint investigation.

Roles (each one is a small function; the trace shows who did what):

- coordinator: reads the complaint, assigns tasks, merges findings into the output;
- order-agent: get_order, get_order_items, get_seller;
- payment-agent: get_payments;
- shipment-agent: get_shipment;
- refund-agent: get_refunds;
- policy-agent: get_policy(topic);
- verifier: no tool calls, cross-checks the draft and downgrades it when a check fails.

Every conclusion is taken from MCP evidence, never from the customer's message: the message is
only used to decide which specialists to ask first.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

# ---------------------------------------------------------------------------------------------
# Complaint reading (rules only, no LLM)
# ---------------------------------------------------------------------------------------------

INTENT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("refund", re.compile(
        r"refund for canceled|haven't received my refund|where is the refund", re.I)),
    ("canceled", re.compile(r"cancel", re.I)),
    ("unavailable", re.compile(r"out of stock|unavailable", re.I)),
    ("delivery", re.compile(r"late|promised date|never received|arrived", re.I)),
    ("payment", re.compile(r"charge|charged|amount taken|payment", re.I)),
]


def read_complaint(message: str) -> str:
    """First matching intent; ``unknown`` means "look at the order and decide from evidence"."""
    for intent, pattern in INTENT_PATTERNS:
        if pattern.search(message):
            return intent
    return "unknown"


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "").replace("T", " "))


def _money(value: float) -> float:
    return round(float(value) + 1e-9, 2)


# ---------------------------------------------------------------------------------------------
# Case context shared by the agents
# ---------------------------------------------------------------------------------------------


@dataclass
class Draft:
    primary_issue: str = "insufficient_evidence"
    case_status: str = "needs_investigation"
    confidence: float = 0.3
    cause: str = "INSUFFICIENT_EVIDENCE"
    parties: list[dict[str, Any]] = field(default_factory=list)
    refund_lines: list[dict[str, Any]] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    cited: list[str] = field(default_factory=list)  # evidence refs that support the conclusion
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    entities: dict[str, list[str]] = field(default_factory=lambda: {
        "order_ids": [], "item_ids": [], "seller_ids": [],
        "payment_references": [], "shipment_ids": [],
    })

    def cite(self, *evidences: dict[str, Any] | None) -> None:
        for evidence in evidences:
            if evidence and evidence["evidence_ref"] not in self.cited:
                self.cited.append(evidence["evidence_ref"])

    def add_entity(self, kind: str, *values: str | None) -> None:
        for value in values:
            if value and value not in self.entities[kind]:
                self.entities[kind].append(value)


class CaseContext:
    def __init__(self, case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter):
        self.case = case
        self.cid: str = case["case_id"]
        self.gateway = gateway
        self.trace = trace
        self.received: set[str] = set()  # every ref the gateway returned in this case
        self.degraded: list[str] = []  # tools that stayed unreachable after retries

    # trace helpers -------------------------------------------------------------------------
    def assign(self, agent: str, code: str) -> None:
        self.trace.emit(case_id=self.cid, event_type="task_assigned", actor="coordinator",
                        target=agent, decision_code=code)

    def handoff(self, agent: str, code: str, refs: list[str] | None = None) -> None:
        self.trace.emit(case_id=self.cid, event_type="handoff", actor=agent,
                        target="coordinator", decision_code=code, evidence_refs=refs or None)

    # tool access ---------------------------------------------------------------------------
    async def fetch(self, agent: str, tool: str, *, required: bool = False,
                    **args: str) -> dict[str, Any] | None:
        """Call one MCP tool for ``agent`` and log that the agent consumed the result.

        ``required=True`` lets a GatewayError propagate (the CLI then writes the
        insufficient_evidence fallback). Otherwise a failed source degrades the case instead.
        """
        if required:
            evidence = await self.gateway.call(tool, case_id=self.cid, **args)
        else:
            outcome = await self.gateway.try_call(tool, case_id=self.cid, **args)
            if not outcome.ok:
                self.degraded.append(tool)
                self.trace.emit(case_id=self.cid, event_type="handoff", actor=agent,
                                target="coordinator", decision_code="SOURCE_UNAVAILABLE",
                                tool_name=tool, attributes={"error_kind": str(outcome.error_kind)})
                return None
            evidence = outcome.evidence
        assert evidence is not None
        self.received.add(evidence["evidence_ref"])
        self.trace.emit(case_id=self.cid, event_type="tool_result_consumed", actor=agent,
                        tool_name=tool, evidence_refs=[evidence["evidence_ref"]])
        return evidence


# ---------------------------------------------------------------------------------------------
# Specialist agents
# ---------------------------------------------------------------------------------------------


async def order_agent(ctx: CaseContext, order_id: str) -> dict[str, Any]:
    ctx.assign("order-agent", "LOOKUP_ORDER")
    order = await ctx.fetch("order-agent", "get_order", required=True, order_id=order_id)
    assert order is not None
    found = order["data"].get("found", True) is not False
    ctx.handoff("order-agent", "ORDER_FOUND" if found else "ORDER_NOT_FOUND",
                [order["evidence_ref"]])
    return order


async def items_agent(ctx: CaseContext, order_id: str, *, with_sellers: bool = False
                      ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    ctx.assign("order-agent", "LOOKUP_ITEMS")
    items = await ctx.fetch("order-agent", "get_order_items", order_id=order_id)
    sellers: list[dict[str, Any]] = []
    if items and with_sellers:
        # Only ids that the item evidence really contains; never a guessed seller id.
        for seller_id in dict.fromkeys(i["seller_id"] for i in items["data"].get("items", [])):
            seller = await ctx.fetch("order-agent", "get_seller", seller_id=seller_id)
            if seller:
                sellers.append(seller)
    ctx.handoff("order-agent", "ITEMS_READY" if items else "ITEMS_UNAVAILABLE",
                [e["evidence_ref"] for e in [items, *sellers] if e])
    return items, sellers


async def payment_agent(ctx: CaseContext, order_id: str) -> dict[str, Any] | None:
    ctx.assign("payment-agent", "CHECK_PAYMENTS")
    payments = await ctx.fetch("payment-agent", "get_payments", order_id=order_id)
    ctx.handoff("payment-agent", "PAYMENTS_READY" if payments else "PAYMENTS_UNAVAILABLE",
                [payments["evidence_ref"]] if payments else None)
    return payments


async def shipment_agent(ctx: CaseContext, order_id: str) -> dict[str, Any] | None:
    ctx.assign("shipment-agent", "CHECK_SHIPMENT")
    shipment = await ctx.fetch("shipment-agent", "get_shipment", order_id=order_id)
    ctx.handoff("shipment-agent", "SHIPMENT_READY" if shipment else "SHIPMENT_UNAVAILABLE",
                [shipment["evidence_ref"]] if shipment else None)
    return shipment


async def refund_agent(ctx: CaseContext, order_id: str) -> dict[str, Any] | None:
    ctx.assign("refund-agent", "CHECK_REFUNDS")
    refunds = await ctx.fetch("refund-agent", "get_refunds", order_id=order_id)
    ctx.handoff("refund-agent", "REFUNDS_READY" if refunds else "REFUNDS_UNAVAILABLE",
                [refunds["evidence_ref"]] if refunds else None)
    return refunds


async def policy_agent(ctx: CaseContext, topic: str, rule: str) -> dict[str, Any] | None:
    ctx.assign("policy-agent", f"POLICY_{topic.upper()}")
    policy = await ctx.fetch("policy-agent", "get_policy", topic=topic)
    if policy:
        ctx.trace.emit(case_id=ctx.cid, event_type="policy_decided", actor="policy-agent",
                       decision_code=rule, evidence_refs=[policy["evidence_ref"]])
    ctx.handoff("policy-agent", rule if policy else "POLICY_UNAVAILABLE",
                [policy["evidence_ref"]] if policy else None)
    return policy


# ---------------------------------------------------------------------------------------------
# Business rules (coordinator), one function per family of issues
# ---------------------------------------------------------------------------------------------


def _captures(payments: dict[str, Any]) -> list[dict[str, Any]]:
    return [p for p in payments["data"].get("payments", []) if p.get("status") == "captured"]


def _order_total(items: dict[str, Any]) -> float:
    return _money(sum(i["price"] + i["freight_value"] for i in items["data"].get("items", [])))


async def resolve_refund_issue(ctx: CaseContext, draft: Draft, order: dict[str, Any],
                               order_id: str) -> bool:
    """refund_pending / refund_failed. Returns False when no refund record exists."""
    refunds = await refund_agent(ctx, order_id)
    if refunds is None:
        return False
    records = refunds["data"].get("refunds", [])
    if not records:
        return False
    refund = sorted(records, key=lambda r: r.get("requested_at") or "")[-1]
    draft.cite(order, refunds)
    draft.add_entity("order_ids", order_id)
    draft.add_entity("payment_references", refund.get("payment_reference"))
    if refund["status"] == "failed":
        policy = await policy_agent(ctx, "refund_sla", "REISSUE_FAILED_REFUND")
        draft.cite(policy)
        draft.primary_issue, draft.case_status, draft.confidence = (
            "refund_failed", "action_required", 0.9)
        draft.cause = "REFUND_FAILED_" + (refund.get("failure_reason") or "unknown").upper()
        draft.parties = [{"party_type": "payment_provider", "party_id": None}]
        draft.refund_lines = [{"reason_code": "REFUND_REISSUE",
                               "amount_brl": _money(refund["amount"]),
                               "entity_id": refund["refund_id"]}]
        draft.actions = ["REISSUE_REFUND", "NOTIFY_CUSTOMER"]
        return True
    if refund["status"] in {"pending", "processing", "requested"}:
        policy = await policy_agent(ctx, "refund_sla", "PENDING_WITHIN_SLA")
        draft.cite(policy)
        expected = _ts(refund.get("expected_by"))
        received = _ts(ctx.case.get("received_at"))
        overdue = bool(expected and received and received > expected)
        draft.primary_issue = "refund_pending"
        draft.cause = "REFUND_OVERDUE" if overdue else "REFUND_WITHIN_SLA"
        draft.case_status = "needs_investigation" if overdue else "no_action"
        draft.confidence = 0.6 if overdue else 0.9
        draft.parties = [{"party_type": "payment_provider", "party_id": None}] if overdue else []
        draft.actions = ["ESCALATE_OVERDUE_REFUND"] if overdue else ["INFORM_CUSTOMER_REFUND_ETA"]
        return True
    return False  # e.g. completed refund: fall through to the payment checks


async def resolve_canceled_or_unavailable(ctx: CaseContext, draft: Draft, order: dict[str, Any],
                                          order_id: str, status: str) -> None:
    unavailable = status == "unavailable"
    items, sellers = (None, [])
    if unavailable:
        items, sellers = await items_agent(ctx, order_id, with_sellers=True)
    payments = await payment_agent(ctx, order_id)
    if payments is None:
        draft.cite(order)
        draft.cause = "PAYMENT_SOURCE_UNAVAILABLE"
        draft.actions = ["ESCALATE_TO_MANUAL_REVIEW"]
        return
    captured = _captures(payments)
    total = _money(sum(p["payment_value"] for p in captured))
    draft.add_entity("order_ids", order_id)
    draft.add_entity("payment_references", *[p["payment_reference"] for p in captured])
    draft.cite(order, payments)
    if total <= 0:
        draft.primary_issue, draft.case_status, draft.confidence = (
            "unsupported_claim", "no_action", 0.8)
        draft.cause = "NO_CAPTURED_PAYMENT"
        draft.actions = ["INFORM_CUSTOMER_NO_CHARGE"]
        return
    policy = await policy_agent(ctx, "refund", "FULL_REFUND_OF_CAPTURED_AMOUNT")
    draft.cite(policy)
    draft.case_status, draft.confidence = "action_required", 0.9
    draft.refund_lines = [{"reason_code": "FULL_REFUND", "amount_brl": total,
                           "entity_id": order_id}]
    draft.actions = ["REFUND_FULL_AMOUNT", "NOTIFY_CUSTOMER"]
    if unavailable:
        draft.primary_issue = "unavailable_order_paid"
        draft.cause = "ITEM_UNAVAILABLE_AFTER_PAYMENT"
        draft.cite(items, *sellers)
        if items:
            draft.add_entity("item_ids", *[i["item_id"] for i in items["data"].get("items", [])])
        seller_ids = [s["data"].get("seller_id") for s in sellers if s["data"].get("found", True)]
        draft.add_entity("seller_ids", *seller_ids)
        draft.parties = ([{"party_type": "seller", "party_id": sid} for sid in seller_ids]
                         or [{"party_type": "seller", "party_id": None}])
    else:
        draft.primary_issue = "canceled_order_paid"
        draft.cause = "CANCELED_ORDER_NOT_REFUNDED"
        draft.parties = [{"party_type": "platform", "party_id": None}]


async def resolve_payment_issue(ctx: CaseContext, draft: Draft, order: dict[str, Any],
                                order_id: str) -> None:
    payments = await payment_agent(ctx, order_id)
    items, _ = await items_agent(ctx, order_id)
    if payments is None or items is None:
        draft.cite(order, payments, items)
        draft.cause = "PAYMENT_SOURCE_UNAVAILABLE"
        draft.actions = ["ESCALATE_TO_MANUAL_REVIEW"]
        return
    captured = _captures(payments)
    paid = _money(sum(p["payment_value"] for p in captured))
    due = _order_total(items)
    draft.add_entity("order_ids", order_id)
    draft.add_entity("payment_references", *[p["payment_reference"] for p in captured])
    draft.cite(order, payments, items)

    # duplicate capture: same authorization_id and same amount
    seen: dict[tuple[str, float], dict[str, Any]] = {}
    duplicates: list[dict[str, Any]] = []
    for p in sorted(captured, key=lambda x: x.get("payment_sequential", 0)):
        key = (p.get("authorization_id"), _money(p["payment_value"]))
        if key in seen:
            duplicates.append(p)
        else:
            seen[key] = p

    if duplicates:
        policy = await policy_agent(ctx, "payments", "REFUND_DUPLICATE_CAPTURE")
        draft.cite(policy)
        draft.primary_issue, draft.case_status, draft.confidence = (
            "duplicate_charge", "action_required", 0.92)
        draft.cause = "DUPLICATE_CAPTURE"
        draft.parties = [{"party_type": "payment_provider", "party_id": None}]
        draft.refund_lines = [{"reason_code": "DUPLICATE_CAPTURE",
                               "amount_brl": _money(p["payment_value"]),
                               "entity_id": p["payment_reference"]} for p in duplicates]
        draft.actions = ["REFUND_DUPLICATE_CAPTURE", "NOTIFY_CUSTOMER"]
    elif paid > due + 0.01:
        policy = await policy_agent(ctx, "payments", "REFUND_OVERCHARGE_DIFFERENCE")
        draft.cite(policy)
        draft.primary_issue, draft.case_status, draft.confidence = (
            "payment_mismatch", "action_required", 0.9)
        draft.cause = "CAPTURED_ABOVE_ORDER_TOTAL"
        draft.parties = [{"party_type": "platform", "party_id": None}]
        draft.refund_lines = [{"reason_code": "OVERCHARGE_DIFFERENCE",
                               "amount_brl": _money(paid - due), "entity_id": order_id}]
        draft.actions = ["REFUND_OVERCHARGE", "NOTIFY_CUSTOMER"]
    elif len(captured) > 1 and abs(paid - due) <= 0.01:
        policy = await policy_agent(ctx, "payments", "SPLIT_PAYMENT_VALID")
        draft.cite(policy)
        draft.primary_issue, draft.case_status, draft.confidence = (
            "valid_split_payment", "no_action", 0.9)
        draft.cause = "VALID_SPLIT_PAYMENT"
        draft.actions = ["EXPLAIN_SPLIT_PAYMENT"]
    else:
        policy = await policy_agent(ctx, "payments", "CAPTURE_MATCHES_ORDER_TOTAL")
        draft.cite(policy)
        draft.primary_issue, draft.case_status, draft.confidence = (
            "unsupported_claim", "no_action", 0.8)
        draft.cause = "PAYMENT_MATCHES_ORDER_TOTAL"
        draft.actions = ["INFORM_CUSTOMER_NO_DISCREPANCY"]


async def resolve_delivery_issue(ctx: CaseContext, draft: Draft, order: dict[str, Any],
                                 order_id: str) -> None:
    shipment = await shipment_agent(ctx, order_id)
    if shipment is None or shipment["data"].get("found") is False:
        draft.cite(order, shipment)
        draft.cause = "SHIPMENT_EVIDENCE_MISSING"
        draft.actions = ["ESCALATE_TO_MANUAL_REVIEW"]
        return
    data, odata = shipment["data"], order["data"]
    draft.add_entity("order_ids", order_id)
    draft.add_entity("shipment_ids", data.get("shipment_id"))
    draft.cite(order, shipment)

    # Source conflict: ask the policy which source is authoritative, then use it.
    delivered = data.get("delivered_at")
    order_delivered = odata.get("order_delivered_customer_date")
    if delivered and order_delivered and delivered != order_delivered:
        policy = await policy_agent(ctx, "data_sources", "CARRIER_TRACKING_AUTHORITATIVE")
        draft.cite(policy)
        # data_sources policy: "Carrier tracking (shipment) is authoritative over the order".
        rule = str(policy["data"].get("delivery_date", "")).lower() if policy else ""
        carrier_wins = rule.startswith(("carrier", "shipment")) or not rule
        selected = "shipment" if carrier_wins else "order"
        if not carrier_wins:
            delivered = order_delivered
        draft.conflicts.append({
            "field": "delivered_at", "sources": ["order", "shipment"],
            "selected_source": selected, "resolution_code": "POLICY_DATA_SOURCES_PRIORITY",
        })
    delivered = delivered or order_delivered
    estimated = data.get("estimated_delivery_date") or odata.get("order_estimated_delivery_date")
    delivered_ts, estimated_ts = _ts(delivered), _ts(estimated)

    if delivered_ts is None or estimated_ts is None:
        draft.cause = "DELIVERY_NOT_CONFIRMED"
        draft.confidence = 0.4
        draft.actions = ["OPEN_CARRIER_INVESTIGATION"]
        return

    late_days = (delivered_ts.date() - estimated_ts.date()).days  # calendar days
    policy = await policy_agent(ctx, "late_delivery",
                                "LATE_COMPENSATE_FREIGHT" if late_days > 0 else "NOT_LATE")
    draft.cite(policy)
    if late_days <= 0:
        draft.primary_issue, draft.case_status, draft.confidence = (
            "unsupported_claim", "no_action", 0.88)
        draft.cause = "DELIVERED_ON_TIME" if data.get("status") == "delivered" \
            else "DELIVERY_RECORDED"
        draft.actions = ["INFORM_CUSTOMER_DELIVERY_ON_TIME"]
        return

    items, sellers = await items_agent(ctx, order_id)
    if items is None or not items["data"].get("items"):
        draft.cite(items)
        draft.cause = "ITEM_EVIDENCE_MISSING"
        draft.confidence = 0.4
        draft.actions = ["ESCALATE_TO_MANUAL_REVIEW"]
        return
    draft.cite(items)
    rows = items["data"]["items"]
    draft.add_entity("item_ids", *[i["item_id"] for i in rows])
    latest_limit = max(_ts(i["shipping_limit_date"]) for i in rows)
    handed = _ts(data.get("handed_to_carrier_at") or odata.get("order_delivered_carrier_date"))
    freight = _money(sum(i["freight_value"] for i in rows))
    draft.case_status, draft.confidence = "action_required", 0.9
    draft.refund_lines = [{"reason_code": "LATE_DELIVERY_FREIGHT", "amount_brl": freight,
                           "entity_id": order_id}]
    draft.actions = ["REFUND_FREIGHT", "NOTIFY_CUSTOMER"]
    if handed is not None and latest_limit is not None and handed > latest_limit:
        draft.primary_issue = "late_delivery_seller"
        draft.cause = "SELLER_LATE_HANDOVER"
        seller_ids = list(dict.fromkeys(i["seller_id"] for i in rows))
        draft.add_entity("seller_ids", *seller_ids)
        draft.parties = [{"party_type": "seller", "party_id": s} for s in seller_ids]
    else:
        draft.primary_issue = "late_delivery_logistics"
        draft.cause = "CARRIER_DELAY"
        draft.parties = [{"party_type": "logistics_provider",
                          "party_id": data.get("carrier_id")}]


# ---------------------------------------------------------------------------------------------
# Verifier
# ---------------------------------------------------------------------------------------------


def verifier(ctx: CaseContext, draft: Draft) -> str:
    """Cross-check the draft. Failed checks downgrade the conclusion, they never 'fix' it."""
    problems: list[str] = []
    refund_total = _money(sum(line["amount_brl"] for line in draft.refund_lines))
    if any(ref not in ctx.received for ref in draft.cited):
        problems.append("UNKNOWN_REF")
    if not draft.cited:
        problems.append("NO_EVIDENCE")
    if draft.case_status == "no_action" and refund_total > 0:
        problems.append("REFUND_ON_NO_ACTION")
    if draft.case_status == "action_required" and not draft.actions:
        problems.append("ACTION_MISSING")
    if draft.primary_issue == "insufficient_evidence" and refund_total > 0:
        problems.append("REFUND_WITHOUT_EVIDENCE")
    if any(line["amount_brl"] < 0 for line in draft.refund_lines):
        problems.append("NEGATIVE_REFUND")
    if ctx.degraded and draft.primary_issue != "insufficient_evidence":
        problems.append("SOURCE_DEGRADED")

    if problems:
        draft.primary_issue = "insufficient_evidence"
        draft.case_status = "needs_investigation"
        draft.confidence = 0.3
        draft.cause = "VERIFIER_" + problems[0]
        draft.parties = [{"party_type": "unknown", "party_id": None}]
        draft.refund_lines = []
        draft.actions = ["ESCALATE_TO_MANUAL_REVIEW"]
        draft.cited = [ref for ref in draft.cited if ref in ctx.received]
    if draft.primary_issue == "insufficient_evidence":
        draft.confidence = min(draft.confidence, 0.4)
        draft.case_status = "needs_investigation"
    draft.confidence = max(0.0, min(1.0, draft.confidence))
    decision = "PASS" if not problems else "DOWNGRADED_" + problems[0]
    ctx.trace.emit(case_id=ctx.cid, event_type="verification_completed", actor="verifier",
                   target="coordinator", decision_code=decision,
                   evidence_refs=draft.cited[:20] or None,
                   attributes={"refund_total": refund_total, "checks_failed": len(problems)})
    return decision


# ---------------------------------------------------------------------------------------------
# Coordinator
# ---------------------------------------------------------------------------------------------


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    ctx = CaseContext(case, gateway, trace)
    draft = Draft()
    order_ids = case.get("referenced_order_ids") or []
    intent = read_complaint(case.get("customer_message", ""))
    trace.emit(case_id=ctx.cid, event_type="task_assigned", actor="coordinator",
               target="coordinator", decision_code=f"INTENT_{intent.upper()}")

    if not order_ids:
        draft.cause = "NO_ORDER_REFERENCED"
        draft.actions = ["REQUEST_ORDER_ID_FROM_CUSTOMER"]
    else:
        order_id = order_ids[0]
        order = await order_agent(ctx, order_id)
        status = order["data"].get("order_status")
        if order["data"].get("found", True) is False:
            # Evidence of absence: the order does not exist, so nothing can be concluded.
            draft.cite(order)
            draft.cause = "ORDER_NOT_FOUND"
            draft.parties = [{"party_type": "unknown", "party_id": None}]
            draft.actions = ["REQUEST_ORDER_DETAILS_FROM_CUSTOMER"]
        elif status in {"canceled", "unavailable"}:
            handled = False
            if status == "canceled":
                handled = await resolve_refund_issue(ctx, draft, order, order_id)
            if not handled:
                await resolve_canceled_or_unavailable(ctx, draft, order, order_id, status)
        elif intent == "delivery":
            await resolve_delivery_issue(ctx, draft, order, order_id)
        elif intent == "refund":
            if not await resolve_refund_issue(ctx, draft, order, order_id):
                await resolve_payment_issue(ctx, draft, order, order_id)
        else:  # payment complaints and anything unclear: check the money first
            await resolve_payment_issue(ctx, draft, order, order_id)

    verifier(ctx, draft)
    refund_total = _money(sum(line["amount_brl"] for line in draft.refund_lines))
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": ctx.cid,
        "assessment": {
            "primary_issue": draft.primary_issue,
            "case_status": draft.case_status,
            "confidence": round(draft.confidence, 2),
        },
        "affected_entities": draft.entities,
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": draft.cause[:80], "rank": 1}],
            "responsible_parties": draft.parties,
        },
        "evidence_refs": draft.cited[:30],
        "data_conflicts": draft.conflicts,
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": refund_total,
            "refund_lines": draft.refund_lines,
        },
        "resolution_actions": list(dict.fromkeys(draft.actions)),
    }
