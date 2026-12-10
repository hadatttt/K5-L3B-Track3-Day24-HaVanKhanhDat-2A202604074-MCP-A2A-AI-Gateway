# Architecture Record · Day 24 · Track 3

Thiết kế của `src/student_agent/workflow.py` (Hà Văn Khánh Đạt · 2A202604074). Chỉ mô tả quyết
định kiểm chứng được qua code, output và trace.

## 1. System overview

```text
inputs/<case_id>.json
   │  (CLI ghi case_received)
   ▼
Coordinator ── read_complaint(): regex → intent (canceled/refund/unavailable/delivery/payment/unknown)
   │
   ├─ task_assigned → order-agent ── get_order (bắt buộc, gateway.call)
   │                                   found=false → insufficient_evidence (trích chính ref này)
   │
   ├─ rẽ nhánh theo EVIDENCE (order_status) trước, intent sau:
   │     canceled    → refund-agent (get_refunds) → có refund: refund_pending / refund_failed
   │                                               → không có: payment-agent → canceled_order_paid
   │     unavailable → order-agent (get_order_items, get_seller nếu có item) + payment-agent
   │                   → unavailable_order_paid
   │     delivery    → shipment-agent (get_shipment) [+ policy data_sources nếu xung đột]
   │                   → không trễ: unsupported_claim; trễ: order-agent (items) → seller / logistics
   │     payment/unknown → payment-agent + order-agent (items)
   │                   → duplicate_charge / payment_mismatch / valid_split_payment / unsupported_claim
   │
   ├─ policy-agent: get_policy(topic) cho luật áp dụng (policy_decided)
   ▼
Verifier (không gọi tool) ── PASS hoặc hạ cấp → verification_completed
   ▼
output dict  (CLI validate schema, ghi outputs/, case_finalized)

Mọi tool call: agent → ResilientGateway (idempotency, retry, timeout) → MCP mock-server (audit)
```

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | `case` (lời khách, `referenced_order_ids`) | Đọc intent bằng regex, giao việc, áp luật nghiệp vụ, ghép output. **Không gọi tool.** | `task_assigned` cho từng agent; output nháp gửi verifier |
| Order/item | `order_id`, `seller_id` lấy từ item evidence | `get_order`, `get_order_items`, `get_seller` | `handoff` `ORDER_FOUND` / `ORDER_NOT_FOUND` / `ITEMS_READY` |
| Payment | `order_id` | `get_payments` | `handoff` `PAYMENTS_READY` (coordinator tính tổng capture, trùng authorization) |
| Shipment | `order_id` | `get_shipment` | `handoff` `SHIPMENT_READY` |
| Refund | `order_id` | `get_refunds` | `handoff` `REFUNDS_READY` |
| Policy | `topic` | `get_policy(topic)` cho đúng loại vấn đề | `policy_decided` + `handoff` với mã luật (vd `REFUND_DUPLICATE_CAPTURE`) |
| Verifier | output nháp + tập ref đã nhận trong case | Kiểm bất biến (mục 6), hạ cấp nếu sai | `verification_completed` `PASS` / `DOWNGRADED_<lý do>` |

Mỗi agent chỉ gọi tool trong miền của mình (hàm `fetch(agent, tool)` ghi rõ actor). Agent chỉ
được gọi khi nhánh nghiệp vụ cần, nên case thanh toán không gọi `get_shipment` và ngược lại.

## 3. Giao tiếp giữa các agent

- Một `CaseContext` cho mỗi case: giữ `case_id`, gateway, trace, tập `received` (ref nhận được
  trong case này) và `degraded` (tool lỗi hẳn). Không có state dùng chung giữa các case.
- Envelope giao việc = `task_assigned(actor=coordinator, target=<agent>, decision_code=<VIỆC>)`;
  trả về = `handoff(actor=<agent>, target=coordinator, decision_code=<KẾT QUẢ>, evidence_refs)`.
- Correlation theo `case_id`: mọi tool call truyền `case_id` của case, mọi trace event cùng `case_id`.
- Điều kiện handoff: agent trả về ngay sau khi nhận evidence (hoặc khi nguồn lỗi:
  `SOURCE_UNAVAILABLE`). Luồng là cây quyết định cố định, mỗi agent gọi tối đa một lần cho mỗi
  `(tool, args)` → không có vòng lặp; timeout mỗi lời gọi do `RetryPolicy.call_timeout` (60s).

## 4. Evidence lifecycle

1. `EvidenceGateway.call` validate envelope `day24-mcp-evidence-v1` (sai → `INVALID_RESPONSE`).
2. `CaseContext.fetch` thêm `evidence_ref` vào `received` và emit `tool_result_consumed`
   (actor = agent, `tool_name`, `evidence_refs`).
3. Coordinator chỉ `cite()` evidence thực sự hỗ trợ kết luận (ví dụ case thanh toán trích order,
   payments, items, policy payments; không trích refund rỗng).
4. `found=false` vẫn được trích làm bằng chứng vắng mặt cho `insufficient_evidence`.
5. CLI gọi `gateway.forget_case(case_id)` sau mỗi case → không tái dùng evidence giữa các case.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | `get_order` (gọi bằng `gateway.call`) hết retry → `GatewayError`, CLI ghi `insufficient_evidence`. Tool khác (gọi bằng `try_call`) → agent báo `SOURCE_UNAVAILABLE`, verifier hạ cấp | `handoff SOURCE_UNAVAILABLE`, `verification_completed DOWNGRADED_SOURCE_DEGRADED`, hoặc `FALLBACK_TOOL_TRANSIENT` |
| Not found | Không: cache âm theo idempotency key | `try_call` để agent hạ cấp kết luận, hoặc fallback của CLI | `FALLBACK_TOOL_NOT_FOUND` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Không dùng LLM: đọc lời khách bằng regex | Rule là đường chính | Không áp dụng |
| Source conflict (`order.order_delivered_customer_date` ≠ `shipment.delivered_at`) | Không | Hỏi `get_policy(data_sources)`; policy nói carrier tracking (shipment) có thẩm quyền → dùng shipment; ghi `data_conflicts` | `policy_decided CARRIER_TRACKING_AUTHORITATIVE` |
| Invalid specialist result (thiếu shipment, items rỗng khi cần tính trách nhiệm, không có ngày giao) | Không | Giữ `insufficient_evidence` / `needs_investigation`, confidence ≤ 0,4, không hoàn tiền | `verification_completed`, cause `SHIPMENT_EVIDENCE_MISSING` / `ITEM_EVIDENCE_MISSING` |

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`).

## 6. Verification invariants

Verifier (`verifier()` trong `workflow.py`) kiểm trước khi chốt:

- mọi ref trong output thuộc tập `received` của chính case (không ref lạ, không ref chéo case);
- có ít nhất một evidence được trích;
- `no_action` ⇒ tổng hoàn tiền = 0; `action_required` ⇒ có `resolution_actions`;
- `insufficient_evidence` ⇒ không hoàn tiền, `needs_investigation`, confidence ≤ 0,4;
- không có dòng hoàn tiền âm; `recommended_refund_brl` = tổng `refund_lines` (làm tròn 2 số);
- có nguồn bị lỗi (`degraded`) mà kết luận không phải `insufficient_evidence` ⇒ hạ cấp;
- confidence kẹp trong [0, 1].

Sai bất kỳ mục nào → hạ xuống `insufficient_evidence` / `needs_investigation`, bỏ tiền hoàn, chỉ
giữ ref hợp lệ; không "sửa" kết luận cho đẹp. Schema đầy đủ do CLI validate sau đó.

## 7. Reproducibility

- Python 3.11.9, cài `pip install -e ".[dev]"` theo `pyproject.toml`; không dùng LLM
  (`LLM_PROVIDER` rỗng), không có random trong `solve_case` (jitter chỉ ở backoff retry).
- Các case chạy tuần tự (CLI), mỗi case ~3,5 lời gọi MCP (352 request / 100 case khi fault=0).
- Lệnh: `day24 mock-server [--fault-rate F]`, `day24 run --note "..."`, `day24 validate`,
  `day24 package`, `day24 verify --mssv 2A202604074`.
- Key MCP chỉ nằm trong `.env` (không commit).
