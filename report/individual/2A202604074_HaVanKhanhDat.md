# Báo cáo Day 24 · Track 3 · Hà Văn Khánh Đạt · 2A202604074

Fork: https://github.com/hadatttt/K5-L3B-Track3-Day24-HaVanKhanhDat-2A202604074-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `4bdf738` (`Du doan thi nghiem`, 2026-12-10T09:42:07Z, trước lần chạy `fault=0` lúc 09:42:15Z)

Cơ sở dự đoán: lần chạy `dev` (fault=0) đo được `requests=352`, `server_calls=352` cho 100 case
(trung bình 3,5 lời gọi/case). Mỗi lời gọi server lỗi độc lập với xác suất `f`; `ResilientGateway`
thử tối đa 3 lần, nên kỳ vọng số retry ≈ 352 × (f + f²) và xác suất một lời gọi hỏng hẳn ≈ f³.
Chỉ `get_order` dùng `gateway.call` (lỗi → CLI fallback); các tool khác dùng `try_call`, lỗi thì
verifier hạ case xuống `insufficient_evidence` chứ không thành fallback.

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Không tiêm lỗi; 352 request = 352 server_calls, không retry |
| `fault=0.05` | ≈ 18 (352 × 0,0525) | 0 | P(một lời gọi lỗi cả 3 lần) = 0,05³ = 0,000125 → kỳ vọng 0,04 lời gọi hỏng hẳn trên 352 |
| `fault=0.2` | ≈ 85 (352 × 0,24) | 0–1 | P(hỏng hẳn) = 0,2³ = 0,008 → ≈ 2,8 lời gọi hỏng hẳn; chỉ 100 lời gọi `get_order` gây fallback → kỳ vọng 0,8 case fallback; 1–2 case khác bị verifier hạ cấp `SOURCE_DEGRADED` |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

- `fault=0`: đúng (0 retry, 0 fallback).
- `fault=0.05`: dự đoán ≈ 18 retry, đo được 17 retry, 0 fallback — sai lệch 1 retry nằm trong dao
  động ngẫu nhiên của tiêm lỗi (kỳ vọng 18,5, độ lệch chuẩn ≈ 4).
- `fault=0.2`: dự đoán ≈ 85 retry và 0–1 fallback; đo được 96 retry và 1 fallback
  (`L3A_MOCK_053`). Retry cao hơn kỳ vọng ~13 % vẫn trong dao động ngẫu nhiên; fallback đúng
  khoảng dự đoán. Dự đoán "1–2 case bị verifier hạ cấp" **sai**: thực tế 0 case `SOURCE_DEGRADED`,
  vì lời gọi duy nhất hỏng hẳn (`failures.transient = 1`) lại là `get_order`, tức đường
  `gateway.call` → fallback của CLI, không phải `try_call`.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | 88bbf0d9e08d | 352 | 352 | 0 | 0 | 0 |
| `fault=0.05` | 88bbf0d9e08d | 352 | 369 | 17 | 0 | 0 |
| `fault=0.2` | 88bbf0d9e08d | 349 | 445 | 96 | 1 | 1 |

Ngoài 3 dòng trên, `runs.csv` có 1 dòng `dev` (trước khi commit dự đoán) và 2 dòng `final`
(server không lỗi, 352 request, 0 retry, 0 fallback). Lần `final` thứ hai chạy lại vì tôi sửa
`workflow.py` chỉ để tách một dòng regex quá 100 ký tự (lỗi `ruff`), logic không đổi; bài được
chấm theo lần `final` cuối.

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? Ở `fault=0.05`, 17 lỗi 503 đều được retry che hết:
  `failures = 0`, `fallback_cases = 0`. Ở `fault=0.2`, retry che 96 lỗi nhưng 1 lời gọi lỗi cả
  3 lần (`failures = 1`) → bắt đầu có fallback (`fallback_cases = 1`). Với 3 lần thử, tỉ lệ lời gọi
  hỏng hẳn là f³: 0,000125 ở `fault=0.05` và 0,008 ở `fault=0.2`.
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? `requests` đếm lời gọi
  logic của agent, `server_calls` đếm mọi lần thử thật tới server; mỗi retry là thêm 1 server_call
  cho cùng 1 request. Ở `fault=0.05`: 369 − 352 = 17 = `retries`. Ở `fault=0.2`: 445 − 349 = 96 =
  `retries`. Ở `fault=0`: 352 = 352. `cache_hits = 0` ở cả 3 điều kiện vì workflow không gọi lại
  cùng `(case_id, tool, args)` trong một case.
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case?
  `L3A_MOCK_053`: `get_order` trả 503 ba lần liên tiếp → `GatewayError(transient)` → CLI ghi
  `insufficient_evidence` / `needs_investigation`, confidence 0,2, không trích ref nào. Ở `fault=0`
  case này là `late_delivery_logistics` hoàn 16,11 BRL phí ship, nên ở lần chạy `fault=0.2` case
  này mất điểm nghiệp vụ. `requests` giảm từ 352 xuống 349 vì 3 lời gọi sau `get_order` của case
  này (shipment, policy, items) không được thực hiện. Lần chạy `final` (fault=0) cho lại kết luận
  đúng, 0 fallback.

## 2. Naive so với resilient (`day24 simulate`)

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
happy_path         OK          4 | OK            4     0     0 -
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó:

- `server_503_twice`: naive crash ngay ở lời gọi đầu (1 call, `RuntimeError 503`). Resilient
  phân loại lỗi bằng `classify()` (chuỗi "503"/"unavailable" thuộc `TRANSIENT_MARKERS` →
  `ErrorKind.TRANSIENT`), `_call_with_retry` chờ backoff (`RetryPolicy.delay`, 0,5s × 2^(n−1) ±
  25 % jitter) rồi thử lại: 4 call, 2 retry, kết quả OK.
- `duplicate_calls`: naive gửi 5 lời gọi tới server; resilient chỉ 2 server call, 3 lần dedup nhờ
  `idempotency_key(case_id, tool, args)` + cache `_results` và `_inflight` (các lời gọi trùng đồng
  thời cùng chờ một future), nên server không bị gọi thừa và evidence_ref không bị nhân bản.

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.
(Ref lấy từ lần chạy `final` cuối cùng trong `results/runs.csv`.)

### 3.1 Một case `insufficient_evidence`

`L3A_MOCK_007` — khách: "I paid for order 17730abf… and never heard back. What happened?".
Regex không khớp intent nào (`INTENT_UNKNOWN`). Coordinator giao `LOOKUP_ORDER` cho order-agent;
`get_order` trả evidence `ev_MOCK_l8O0q7nJCyPntW3HWzMG9eFMLCXUk7fp` với `data.found = false`
(order-agent handoff `ORDER_NOT_FOUND`). Đây là **bằng chứng vắng mặt**: đơn không tồn tại trong
hệ thống nên không thể kiểm tra thanh toán hay giao hàng. Kết luận `insufficient_evidence`,
`needs_investigation`, confidence 0,3, hoàn 0, hành động `REQUEST_ORDER_DETAILS_FROM_CUSTOMER`,
trích đúng một ref trên; verifier `PASS`. Không phải `unsupported_claim` vì không có evidence nào
nói ngược lời khách — chỉ là không có evidence. Không gọi thêm payment/shipment vì mọi tool khác
cũng theo `order_id` không tồn tại.

### 3.2 Một case có `data_conflicts`

`L3A_MOCK_021` — khách: "arrived 22 days late. I want compensation." Intent `DELIVERY`.
order-agent `get_order` (`ev_MOCK_WxwZuNebUKCbG4FeFv93mq6YSMbxefPd`): giao 2018-01-08 17:35.
shipment-agent `get_shipment` (`ev_MOCK_U4u2W5arjoNd_nyHTN6EhL9hQeGjgNoF`): giao 2018-01-09 19:35.
Hai nguồn lệch → policy-agent gọi `get_policy(data_sources)`
(`ev_MOCK_Kas0cpkn9t9xGrjYIXvr5jUtRenaFcvU`): "Carrier tracking (shipment) is authoritative" → dùng
shipment, ghi `data_conflicts = [{field: delivered_at, sources: [order, shipment],
selected_source: shipment, resolution_code: POLICY_DATA_SOURCES_PRIORITY}]`. Ngày hẹn
2017-12-18 → trễ 22 ngày lịch (khớp lời khách, nhưng tính từ evidence). Policy `late_delivery`
(`ev_MOCK_fyV9xyehPECx43ddRumue8Qct3axRFFP`): hoàn tổng freight. Items
(`ev_MOCK_9Eoh6ULCsODfgXGcExqM0wYjEvNOJmdu`): `shipping_limit_date` muộn nhất 2017-12-04 03:31, bàn
giao 2017-11-29 18:59 → seller giao đúng hạn → `late_delivery_logistics`, bên chịu trách nhiệm
`logistics_provider` `carrier_loggi`, hoàn 14,10 BRL, confidence 0,9. Ở case này xung đột không
đổi kết luận (cả hai ngày đều trễ), nhưng ghi lại để người duyệt thấy nguồn nào được chọn.

### 3.3 Một case bạn làm sai hoặc không chắc

`L3A_MOCK_032` — khách: "came way after the promised date". Shipment: giao 2018-08-17 **01:56**,
hẹn 2018-08-16. Theo quy tắc ngày lịch thì trễ 1 ngày → `late_delivery_logistics` (bàn giao
2018-08-14 15:30 trước hạn seller 2018-08-16 15:55), hoàn freight 12,57 BRL. Tôi không chắc vì:
(1) chỉ trễ 2 giờ sau nửa đêm, nếu đáp án so theo giờ thì sẽ là `unsupported_claim`; tôi chọn ngày
lịch vì policy `late_delivery` ghi rõ "delivery date (calendar day)". (2) Các trường không có
quy tắc trong policy mà tôi tự chọn: `responsible_parties` của `canceled_order_paid` (đặt
`platform`), `payment_mismatch` (`platform`), `duplicate_charge` (`payment_provider`), và
`refund_pending` trong SLA đặt `no_action` với danh sách bên chịu trách nhiệm rỗng. Nếu scorer
có ràng buộc khác, các case này mất một phần điểm nghiệp vụ. Cách sửa: khi có điểm public của
scorer, so từng nhóm `primary_issue` để chỉnh party/status, không đổi logic phân loại.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | 11 loại vấn đề phân bố gần đều (9–10 case/loại) và mỗi case chỉ có một vấn đề rõ ràng; luật của tôi (vd "trùng = cùng `authorization_id` và cùng số tiền") khớp dữ liệu sinh nhưng chưa được thử với đơn có nhiều vấn đề cùng lúc hay refund một phần, nên độ chính xác thực tế sẽ thấp hơn |
| Lời khiếu nại sinh từ mẫu câu | Regex 5 nhóm intent đọc đúng mọi câu mẫu tiếng Anh; với tin nhắn thật (tiếng Bồ Đào Nha, viết tắt, nhiều ý) regex sẽ trượt. Vì tôi rẽ nhánh theo `order_status` trước nên đơn huỷ/hết hàng vẫn đúng, nhưng phân biệt "giao trễ" với "thanh toán" phụ thuộc hoàn toàn vào intent |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi 503 độc lập, đều theo xác suất, không có độ trễ mạng thật: số đo `fault=0.2` (96 retry, 1 fallback) chỉ đúng cho lỗi ngẫu nhiên không tương quan; một sự cố kéo dài vài phút (lỗi tương quan) sẽ làm mọi case trong khoảng đó fallback, và retry 3 lần với backoff tối đa ~2s không che được |
| Chấm bằng scorer so với đáp án có sẵn | Đáp án chứa lựa chọn của người ra đề cho các trường policy không nói (bên chịu trách nhiệm, `case_status` của refund đang chờ); điểm cao nghĩa là khớp quy ước của bộ case, không chứng minh kết luận đúng với nhân viên CSKH thật |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

- Claude Code (Claude Opus 5.5): hỗ trợ cài đặt môi trường, khảo sát evidence qua MCP, viết
  `solve_case` (coordinator, các agent, verifier), soạn `ARCHITECTURE.md` và bản nháp báo cáo.
  Tôi đã đọc lại và giải thích được từng nhánh trong `workflow.py`.
- Tài liệu: `README.md`, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`,
  `contracts/schemas/l3a-output-v2.schema.json`, `contracts/scoring/scoring-policy-v2.json`.
- Không trao đổi bài với học viên khác.

## 6. Bonus (nếu làm)

Làm cả hai bài. Code trong `advanced/`, cách chạy trong [advanced/README.md](../../advanced/README.md).
Test: `pytest -q advanced/tests` → 13 passed (client in-process cho MCP Apps, thứ tự sự kiện cho
AG-UI).

**Bài 1 · MCP Apps (`advanced/case_review/`).** Server `case-review` chỉ đọc `outputs/` và
`traces/`: `review_case` (gắn `ui://case-review/review.html`, MIME `text/html;profile=mcp-app`,
trả `structuredContent` + text tóm tắt), `flag_case` (`visibility=["app"]`, idempotent theo
`(case_id, reason_code)`, ghi `review/flags.jsonl`), `list_cases`, `list_flagged`. `case_id`
được kiểm bằng `CASE_ID_PATTERN` trước khi đọc file (`../secrets` bị từ chối, có test). UI là HTML
tự chứa, nói JSON-RPC qua `postMessage` (`ui/initialize`, `initialized`, `tool-input`,
`tool-result`, `tools/call`, `size-changed`), chỉ nhận message từ `window.parent`, render bằng
`textContent`. Demo bằng host tối giản `demo_host.py` (đóng vai `examples/basic-host`): duyệt
`L3A_MOCK_002`, `L3A_MOCK_021` (có data conflict), `L3A_MOCK_032`, và đánh dấu `L3A_MOCK_032` lý do
`NEEDS_HUMAN_REVIEW` (case tôi không chắc ở mục 3.3). Ghi chú trung thực: công cụ tự động hoá
trình duyệt của tôi không bấm được vào nút bên trong iframe sandbox, nên lần đánh dấu được gửi
bằng cùng lời gọi MCP `flag_case` mà UI gửi; nút Flag trong UI được kiểm bằng tay. Ảnh chụp được
lấy trước lần chạy `final` cuối, nên `ev_...` trong ảnh khác ref trong `submission.zip`.

![review 021](../../advanced/docs/case-review-021-conflict.jpg)
![review 032 flagged](../../advanced/docs/case-review-032-flagged.jpg)

**Bài 2 · AG-UI (`advanced/agui/`).** `POST /agent` nhận `RunAgentInput`, stream SSE. Không sửa
`solve_case`: `ObservingGateway` bọc `ResilientGateway` → `TOOL_CALL_START/ARGS/END/RESULT`
(RESULT chỉ có `evidence_ref`, `domain`, `found`, số lần retry); `ObservingTrace` bọc `TraceWriter`
→ `STEP_STARTED/FINISHED` theo `task_assigned`/`handoff` và `STATE_DELTA add /timeline/-`; output
→ `STATE_DELTA replace /output` + tin nhắn tóm tắt. Trace demo ghi vào `traces/agui-trace.jsonl`,
không trộn vào trace nộp bài. Chat trả lời chỉ từ output của cùng `threadId` (luật từ khoá, không
LLM). Lỗi solver → `RUN_ERROR` và dừng stream. Demo với `day24 mock-server --fault-rate 0.05`:
`L3A_MOCK_002` có `get_order` bị 503, timeline hiện "retried ×1" và điều tra vẫn hoàn tất.

![AG-UI timeline](../../advanced/docs/agui-timeline-021.jpg)
![AG-UI retry](../../advanced/docs/agui-retry-fault005.jpg)

Thảo luận ngắn: tách server duyệt khỏi Evidence Gateway để người duyệt không thể sinh evidence
mới hay sửa output (chỉ đọc + ghi cờ riêng); nên bắt người duyệt khi confidence < 0,6, có
`data_conflicts`, hoặc hoàn tiền lớn; không đưa key, prompt, dữ liệu khách đầy đủ qua `postMessage`
hay SSE — vì vậy `TOOL_CALL_RESULT` chỉ mang tóm tắt.
