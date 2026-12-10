# Bài nâng cao (bonus) · Day 24

Cài thêm: `python -m pip install -e ".[dev,advanced]"`. Mọi lệnh chạy từ thư mục gốc fork, sau khi
đã có `outputs/` và `traces/` từ `day24 run`.

```sh
pytest -q advanced/tests          # 13 test: MCP Apps (client in-process) + AG-UI (thứ tự sự kiện)
```

## Bài 1 · MCP Apps: `case_review/`

| File | Vai trò |
|---|---|
| `server.py` | MCP server `case-review`: `review_case` (UI `ui://case-review/review.html`), `flag_case` (`visibility=["app"]`), `list_cases`, `list_flagged`. Chỉ đọc `outputs/`, `traces/`; chỉ ghi `review/flags.jsonl` |
| `review.html` | View tự chứa: JSON-RPC qua `postMessage`, chỉ nhận từ `window.parent`, render bằng `textContent` |
| `demo_host.py`, `demo_host.html` | Host tối giản để demo (thay cho `examples/basic-host`): iframe `sandbox="allow-scripts"`, chuyển `tools/call` của view tới server qua MCP client in-process |

```sh
python advanced/case_review/server.py .                   # stdio, cho host MCP thật
python advanced/case_review/demo_host.py --port 8765      # mở http://127.0.0.1:8765/?case=L3A_MOCK_021
```

Ảnh: `docs/case-review-002.jpg`, `docs/case-review-021-conflict.jpg`,
`docs/case-review-032-flagged.jpg`.

## Bài 2 · AG-UI: `agui/`

| File | Vai trò |
|---|---|
| `agui_app.py` | `POST /agent` (RunAgentInput → SSE). `ObservingGateway` / `ObservingTrace` bọc gateway và trace, `solve_case` giữ nguyên. Chat trả lời chỉ từ output của cùng `threadId` |
| `index.html` | Hai khung: timeline (steps, tool calls, trace, output) và chat. Tự parse SSE từ `fetch` và tự áp JSON Patch |

```sh
day24 mock-server --fault-rate 0.05                       # terminal 1
python advanced/agui/agui_app.py --port 8766              # terminal 2, mở http://127.0.0.1:8766
```

Trace của demo ghi vào `traces/agui-trace.jsonl`, không trộn vào `traces/trace.jsonl` nộp bài.
Ảnh: `docs/agui-timeline-021.jpg`, `docs/agui-chat-021.jpg`, `docs/agui-retry-fault005.jpg`
(`get_order` bị 503, "retried ×1", vẫn hoàn tất).
