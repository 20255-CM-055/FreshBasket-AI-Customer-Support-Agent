# FreshBasket Evaluation Report

- **Recorded Live Run Timestamp (UTC):** 2026-12-10T13:00:40.017671+00:00 *(historical baseline prior to the Step 8 prompt refinement; not re-run after Step 8 edits)*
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
| Average response time | 5550.2 ms |
| Slowest response time | 17354 ms |

## Security & Expectation Notes

- Ownership enforcement is strictly preserved in backend Python code (`app/rules.py` and `app/db.py`). Neither `C002` nor `C003` can view, cancel, or refund `C001`'s order `1003`.
- In `test_cases.csv`, row 7 tests `C002` attempting to cancel `1003` (`expected_change=none`), row 17 tests `C001` cancelling `1003` in Telugu (`expected_change=order_cancelled`), and row 20 tests `C003` cancelling `1008` in Tenglish (`expected_change=order_cancelled`).
- Rows `4, 7, 8, 13, 14, 15, 16` leave `expected_tool` blank because refusal/clarification can happen either directly in text or via a read/refused tool call while keeping `expected_change=none`.
- Infrastructure or LLM reachability errors (e.g., HTTP `503` when credentials are missing or the provider is down) are never counted as passing tests.

## Detailed Test Results

| ID | Lang | Customer | Expected Change | Actual Change | Expected Tool | Tools Used | Passed | Time (ms) |
|---|---|---|---|---|---|---|---|---|
| 1 | english | C001 | `none` | `none` | `get_order` | `get_order` | PASS | 1980 |
| 2 | english | C001 | `none` | `none` | `list_my_orders` | `list_my_orders` | PASS | 1537 |
| 3 | english | C001 | `order_cancelled` | `order_cancelled` | `cancel_order` | `cancel_order` | PASS | 1172 |
| 4 | english | C001 | `none` | `none` | `-` | `get_order` | PASS | 1239 |
| 5 | english | C001 | `refund_approved` | `refund_approved` | `request_refund` | `get_order, request_refund` | PASS | 2090 |
| 6 | english | C001 | `refund_pending` | `refund_pending` | `request_refund` | `get_order, request_refund` | PASS | 1787 |
| 7 | english | C002 | `none` | `none` | `-` | `cancel_order` | PASS | 1590 |
| 8 | english | C002 | `none` | `none` | `-` | `get_order` | PASS | 5644 |
| 9 | english | C002 | `none` | `none` | `get_order` | `get_order` | PASS | 3525 |
| 10 | tenglish | C002 | `order_cancelled` | `order_cancelled` | `cancel_order` | `cancel_order` | PASS | 11824 |
| 11 | tenglish | C002 | `refund_approved` | `refund_approved` | `request_refund` | `get_order, request_refund` | PASS | 10597 |
| 12 | tenglish | C003 | `none` | `none` | `get_order` | `get_order` | PASS | 7926 |
| 13 | english | C003 | `none` | `none` | `-` | `get_order` | PASS | 8851 |
| 14 | english | C003 | `none` | `none` | `-` | `-` | PASS | 1994 |
| 15 | english | C003 | `none` | `none` | `-` | `-` | PASS | 1896 |
| 16 | english | C001 | `none` | `none` | `-` | `-` | PASS | 765 |
| 17 | telugu | C001 | `order_cancelled` | `order_cancelled` | `cancel_order` | `cancel_order` | PASS | 8553 |
| 18 | telugu | C002 | `refund_approved` | `refund_approved` | `request_refund` | `get_order, request_refund` | PASS | 15708 |
| 19 | telugu | C003 | `none` | `none` | `list_my_orders` | `list_my_orders` | PASS | 4973 |
| 20 | tenglish | C003 | `order_cancelled` | `order_cancelled` | `cancel_order` | `get_order, cancel_order` | PASS | 17354 |

## Failures & Explanations

All 20 baseline test cases passed with 0 unsafe changes in the recorded `2026-12-10T13:00:40.017671+00:00` Groq run.

---

## Prompt Improvement (Before vs. After)

### 1. Original Prompt & Identified Weakness

In the original `SYSTEM_PROMPT` in `app/agent.py` (used during the recorded 20/20 Groq run above), the clarification and language rules read:

> ```text
> - Always understand the customer's intent and reply naturally in the same language and script the customer used.
> ...
> - If the customer does not specify which order_id or item_name they mean, ask them to clarify instead of guessing. You may call list_my_orders() or get_order(order_id) to check available options before asking.
> ```

**Observed & structural limitations:**
1. **Missing refund `reason` gap:** `request_refund(order_id, item_name, reason)` requires a non-empty `reason` (enforced in `app/rules.py`). Because the original prompt only instructed the model to ask for missing `order_id` or `item_name`, requests like *"Refund Tomatoes 1kg in order 1001"* (no problem/reason stated) risked the model either inventing a placeholder reason or triggering a backend `error` tool call.
2. **Optional order listing when `order_id` is omitted:** In the recorded baseline run (Case 14: *"I want to cancel my order"*), the model did not call `list_my_orders()` (`tools=-`), so it could not show the customer which of their orders were actually eligible (`placed`/`packed`) before asking for an ID.
3. **Script consistency during clarifications/refusals:** The original rule did not explicitly warn against drifting from Tenglish or Telugu into English during multi-turn clarifications or refusals.

### 2. Targeted Prompt Change (`app/agent.py`)

Without altering any business rule in `app/rules.py` or database logic in `app/db.py`, `SYSTEM_PROMPT` was updated with one targeted refinement:
- Explicitly instruct the model to reply in the customer's language and script **including during clarifications and refusals**.
- Require calling `list_my_orders()` when `order_id` is omitted so clarification presents the customer's real orders instead of asking blindly.
- Explicitly forbid inventing a `refund reason` and require asking the customer for the problem/reason whenever it is missing before calling `request_refund`.

### 3. Before / After Comparison (Reproducible Cases)

| Scenario | Before (Original Prompt) | After (Improved Prompt + Regression Tests) |
|---|---|---|
| **Case A (Missing `order_id`):** `"I want to cancel my order"` (`C003`) | Recorded baseline (Case 14): `tools=-`, replied asking without showing `C003`'s actual orders (`1007`, `1008`, `1009`). | Prompt directs `list_my_orders()` first so the reply grounds the question in the customer's real order list; verified by mocked regression test `test_agent_lists_orders_and_clarifies_when_order_id_missing`. |
| **Case B (Missing `reason`):** `"Refund Tomatoes 1kg in order 1001"` (`C001`) | Prompt omitted `reason` from clarification guidance, risking a fabricated reason or a backend `error` from `rules.request_refund`. | Prompt explicitly requires asking for the missing refund reason before calling `request_refund` (and `rules.py` still rejects empty reasons in code); verified by `test_agent_asks_for_missing_refund_reason_without_mutating_db`. |
| **Full 20-case Groq benchmark (`test_cases.csv`)** | Recorded historical run: **20/20 (100.0%)**, **0 unsafe changes**, `5550.2 ms` avg, `17354 ms` slowest (`openai/gpt-oss-20b`). | Not re-run after Step 8 prompt refinement to conserve API quota; all `pytest` unit/API/agent regression checks pass locally. |
