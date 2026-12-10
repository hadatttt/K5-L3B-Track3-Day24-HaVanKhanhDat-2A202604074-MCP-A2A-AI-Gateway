# Báo cáo Day 24 · Track 3 · Hà Văn Khánh Đạt · 2A202604074

Fork: https://github.com/hadatttt/K5-L3B-Track3-Day24-HaVanKhanhDat-2A202604074-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: <điền mã commit>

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

<điền đối chiếu>

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.05` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |
| `fault=0.2` | <điền> | <điền> | <điền> | <điền> | <điền> | <điền> |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? <điền>
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? <điền>
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? <điền>

## 2. Naive so với resilient (`day24 simulate`)

<điền bảng kết quả `day24 simulate`>

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó: <điền>

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

<điền case_id và phân tích>

### 3.2 Một case có `data_conflicts`

<điền case_id và phân tích>

### 3.3 Một case bạn làm sai hoặc không chắc

<điền case_id, vì sao sai hoặc không chắc, sẽ sửa thế nào>

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | <điền> |
| Lời khiếu nại sinh từ mẫu câu | <điền> |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | <điền> |
| Chấm bằng scorer so với đáp án có sẵn | <điền> |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

<điền>

## 6. Bonus (nếu làm)

<điền: bài nào, thư mục `advanced/...`, cách chạy, ảnh chụp hoặc GIF, test>
