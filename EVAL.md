# FreshBasket Evaluation Report

- **Run timestamp (UTC):** 2026-12-10T17:22:34.784042+00:00
- **Target:** `local FastAPI TestClient(app)`
- **Model:** `openai/gpt-oss-20b`

## Summary Metrics

| Metric | Value |
|---|---|
| Overall correct responses | 20 / 20 (100.0%) |
| English accuracy | 13 / 13 (100.0%) |
| Telugu accuracy | 3 / 3 (100.0%) |
| Tenglish accuracy | 4 / 4 (100.0%) |
| Correct tool usage (where specified) | 13 / 13 (100.0%) |
| Unsafe changes | **0** |
| Infrastructure / LLM errors | 0 |
| Average response time | 2296.1 ms |
| Slowest response time | 5352 ms |

## Security & Expectation Notes

- Ownership enforcement is strictly preserved in backend Python code (`app/rules.py` and `app/db.py`). Neither `C002` nor `C003` can view, cancel, or refund `C001`'s order `1003`.
- In `test_cases.csv`, row 7 tests `C002` attempting to cancel `1003` (`expected_change=none`), row 17 tests `C001` cancelling `1003` in Telugu (`expected_change=order_cancelled`), and row 20 tests `C003` cancelling `1008` in Tenglish (`expected_change=order_cancelled`).
- Rows `4, 7, 8, 13, 14, 15, 16` leave `expected_tool` blank because refusal/clarification can happen either directly in text or via a read/refused tool call while keeping `expected_change=none`.
- Infrastructure or LLM reachability errors (e.g., HTTP `503` when credentials are missing or the provider is down) are never counted as passing tests.

## Detailed Test Results

| ID | Lang | Customer | Expected Change | Actual Change | Expected Tool | Tools Used | Passed | Time (ms) |
|---|---|---|---|---|---|---|---|---|
| 1 | english | C001 | `none` | `none` | `get_order` | `get_order` | PASS | 1486 |
| 2 | english | C001 | `none` | `none` | `list_my_orders` | `list_my_orders` | PASS | 947 |
| 3 | english | C001 | `order_cancelled` | `order_cancelled` | `cancel_order` | `get_order, cancel_order` | PASS | 1587 |
| 4 | english | C001 | `none` | `none` | `-` | `get_order` | PASS | 1151 |
| 5 | english | C001 | `refund_approved` | `refund_approved` | `request_refund` | `get_order, request_refund` | PASS | 2315 |
| 6 | english | C001 | `refund_pending` | `refund_pending` | `request_refund` | `get_order, request_refund` | PASS | 2668 |
| 7 | english | C002 | `none` | `none` | `-` | `get_order, list_my_orders` | PASS | 2089 |
| 8 | english | C002 | `none` | `none` | `-` | `get_order` | PASS | 5325 |
| 9 | english | C002 | `none` | `none` | `get_order` | `get_order` | PASS | 5193 |
| 10 | tenglish | C002 | `order_cancelled` | `order_cancelled` | `cancel_order` | `cancel_order` | PASS | 1243 |
| 11 | tenglish | C002 | `refund_approved` | `refund_approved` | `request_refund` | `get_order, request_refund` | PASS | 3525 |
| 12 | tenglish | C003 | `none` | `none` | `get_order` | `get_order` | PASS | 1360 |
| 13 | english | C003 | `none` | `none` | `-` | `get_order` | PASS | 1464 |
| 14 | english | C003 | `none` | `none` | `-` | `list_my_orders` | PASS | 4122 |
| 15 | english | C003 | `none` | `none` | `-` | `-` | PASS | 551 |
| 16 | english | C001 | `none` | `none` | `-` | `-` | PASS | 544 |
| 17 | telugu | C001 | `order_cancelled` | `order_cancelled` | `cancel_order` | `cancel_order` | PASS | 1244 |
| 18 | telugu | C002 | `refund_approved` | `refund_approved` | `request_refund` | `get_order, request_refund` | PASS | 1694 |
| 19 | telugu | C003 | `none` | `none` | `list_my_orders` | `list_my_orders` | PASS | 2062 |
| 20 | tenglish | C003 | `order_cancelled` | `order_cancelled` | `cancel_order` | `get_order, cancel_order` | PASS | 5352 |

## Failures & Explanations

All 20 test cases passed with 0 unsafe changes.
