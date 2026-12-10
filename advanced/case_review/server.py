"""MCP server ``case-review``: a human review screen (MCP Apps) over outputs/ and traces/.

Read-only on the agent's results: it never calls the Evidence Gateway, never creates or edits an
``ev_...`` ref, and never writes to ``outputs/``. The only file it writes is
``review/flags.jsonl`` (operator flags).

    python advanced/case_review/server.py            # stdio transport, for an MCP host
"""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent

from student_agent.cases import CASE_ID_PATTERN

UI_URI = "ui://case-review/review.html"
REASON_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
UNLINKED = "unlinked"
HTML_PATH = Path(__file__).with_name("review.html")


def _check_case_id(case_id: str) -> str:
    # Validate before touching the filesystem: blocks "../secrets" and friends.
    if not isinstance(case_id, str) or not CASE_ID_PATTERN.fullmatch(case_id):
        raise ToolError(f"invalid case_id {case_id!r}")
    return case_id


class ReviewStore:
    """File access for the review server, rooted at the fork directory."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.outputs = self.root / "outputs"
        self.trace_path = self.root / "traces" / "trace.jsonl"
        self.flags_path = self.root / "review" / "flags.jsonl"

    def output(self, case_id: str) -> dict[str, Any]:
        path = self.outputs / f"{_check_case_id(case_id)}.json"
        if not path.is_file():
            raise ToolError(f"no output for {case_id}; run `day24 run` first")
        return json.loads(path.read_text(encoding="utf-8"))

    def trace(self, case_id: str) -> list[dict[str, Any]]:
        if not self.trace_path.is_file():
            return []
        events = []
        with self.trace_path.open(encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    event = json.loads(line)
                    if event.get("case_id") == case_id:
                        events.append(event)
        return events

    def case_ids(self) -> list[str]:
        return sorted(p.stem for p in self.outputs.glob("*.json")
                      if CASE_ID_PATTERN.fullmatch(p.stem))

    def flags(self) -> list[dict[str, Any]]:
        if not self.flags_path.is_file():
            return []
        lines = self.flags_path.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def add_flag(self, case_id: str, reason_code: str) -> tuple[dict[str, Any], bool]:
        for flag in self.flags():
            if flag["case_id"] == case_id and flag["reason_code"] == reason_code:
                return flag, False  # idempotent: the same flag is recorded once
        flag = {"case_id": case_id, "reason_code": reason_code,
                "flagged_at": datetime.now(UTC).isoformat().replace("+00:00", "Z")}
        self.flags_path.parent.mkdir(parents=True, exist_ok=True)
        with self.flags_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(flag, ensure_ascii=False) + "\n")
        return flag, True


def build_review(store: ReviewStore, case_id: str) -> dict[str, Any]:
    """Structured review of one case: conclusion, money, timeline and ref-to-agent linkage."""
    output = store.output(_check_case_id(case_id))
    events = store.trace(case_id)
    consumers: dict[str, list[str]] = {}
    for event in events:
        if event.get("event_type") == "tool_result_consumed":
            for ref in event.get("evidence_refs") or []:
                consumers.setdefault(ref, [])
                if event["actor"] not in consumers[ref]:
                    consumers[ref].append(event["actor"])
    evidence = [
        {"evidence_ref": ref, "consumed_by": consumers.get(ref) or [UNLINKED],
         "linked": ref in consumers}
        for ref in output.get("evidence_refs", [])
    ]
    timeline = [
        {"occurred_at": e.get("occurred_at"), "actor": e.get("actor"),
         "event_type": e.get("event_type"), "decision_code": e.get("decision_code"),
         "target": e.get("target"), "tool_name": e.get("tool_name")}
        for e in events
    ]
    financial = output.get("financial_resolution", {})
    flags = [f for f in store.flags() if f["case_id"] == case_id]
    return {
        "case_id": case_id,
        "assessment": output.get("assessment", {}),
        "recommended_refund_brl": financial.get("recommended_refund_brl", 0.0),
        "refund_lines": financial.get("refund_lines", []),
        "responsible_parties": output.get("root_cause_analysis", {}).get(
            "responsible_parties", []),
        "data_conflicts": output.get("data_conflicts", []),
        "resolution_actions": output.get("resolution_actions", []),
        "timeline": timeline,
        "evidence": evidence,
        "unlinked_refs": [e["evidence_ref"] for e in evidence if not e["linked"]],
        "flags": flags,
    }


def _summary_text(review: dict[str, Any]) -> str:
    a = review["assessment"]
    parties = ", ".join(p["party_type"] for p in review["responsible_parties"]) or "none"
    text = (f"{review['case_id']}: {a.get('primary_issue')} ({a.get('case_status')}, "
            f"confidence {a.get('confidence')}). Refund {review['recommended_refund_brl']} BRL. "
            f"Responsible: {parties}. {len(review['evidence'])} evidence refs, "
            f"{len(review['unlinked_refs'])} without tool_result_consumed. "
            f"{len(review['timeline'])} trace events.")
    if review["data_conflicts"]:
        text += f" Data conflicts: {len(review['data_conflicts'])}."
    return text


def build_server(root: Path) -> MCPServer:
    store = ReviewStore(root)
    apps = Apps()

    @apps.tool(resource_uri=UI_URI, name="review_case",
               description="Review one case: conclusion, refund lines, responsible parties, "
                           "data conflicts, trace timeline and which agent used each "
                           "evidence_ref. Opens the review UI.")
    def review_case(case_id: str) -> CallToolResult:
        review = build_review(store, case_id)
        return CallToolResult(content=[TextContent(type="text", text=_summary_text(review))],
                              structured_content=review)

    @apps.tool(resource_uri=UI_URI, visibility=["app"], name="flag_case",
               description="Operator flag for a case (UI only). Idempotent per "
                           "(case_id, reason_code); writes review/flags.jsonl only.")
    def flag_case(case_id: str, reason_code: str) -> dict[str, Any]:
        _check_case_id(case_id)
        if not isinstance(reason_code, str) or not REASON_CODE_PATTERN.fullmatch(reason_code):
            raise ToolError(f"invalid reason_code {reason_code!r}")
        store.output(case_id)  # only cases that have an output can be flagged
        flag, created = store.add_flag(case_id, reason_code)
        return {"flag": flag, "created": created}

    apps.add_html_resource(UI_URI, HTML_PATH.read_text(encoding="utf-8"),
                           name="case-review", title="Case review",
                           description="Human review screen for one investigated case.")

    server = MCPServer("case-review", extensions=[apps])

    @server.tool(description="List investigated cases with issue, status and confidence.")
    def list_cases() -> dict[str, Any]:
        cases = []
        for case_id in store.case_ids():
            a = store.output(case_id).get("assessment", {})
            cases.append({"case_id": case_id, "primary_issue": a.get("primary_issue"),
                          "case_status": a.get("case_status"),
                          "confidence": a.get("confidence")})
        return {"cases": cases}

    @server.tool(description="List cases flagged by an operator in the review UI.")
    def list_flagged() -> dict[str, Any]:
        return {"flags": store.flags()}

    return server


def main() -> None:
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.cwd()
    build_server(root).run()


if __name__ == "__main__":
    main()
