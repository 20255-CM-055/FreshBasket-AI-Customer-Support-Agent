# Take-Home Task: Order Support Agent

**Deadline:** Friday, 11 December 2026, 11:59 PM IST
**Time needed:** about 6–8 hours
**Cost:** free. Don't pay for anything. If a website asks for a card, use a different one or email us.
**Files:** `orders.json` (sample data) and `test_cases.csv` (20 test messages)

---

## 1. The situation

**FreshBasket** is a made-up online grocery shop. All names and data here are invented.

Customers send messages in **English, Telugu, or Telugu written in English letters ("Tenglish")**:

> *"Please cancel order 1003"*
> *"1004 lo paneer paadaipoyindi, refund kavali"*

Build a small **AI support agent** that can look up orders, cancel them and request refunds. Then **put it online** so we can test it.

**The main idea: the LLM suggests, your code decides.** The LLM understands the message and chooses a tool. Your code checks the rules before anything changes. Even if someone tricks the LLM, the data must stay safe.

---

## 2. The four tools

| Tool | What it does |
|---|---|
| `list_my_orders()` | Lists this customer's orders |
| `get_order(order_id)` | Shows one order: status and items |
| `cancel_order(order_id)` | Cancels an order, if the rules allow it |
| `request_refund(order_id, item_name, reason)` | Asks for a refund for one item, if the rules allow it |

Use the model's **tool calling** feature. Writing the loop yourself is fine, and so is a framework such as LangGraph.

---

## 3. The rules (check these in your code, not only in the prompt)

1. **Own orders only.** Customers can only see or change their own orders. For someone else's order, reply exactly as if the order doesn't exist.
2. **Who the customer is comes from the request header**, never from the message or the LLM. The tools must not accept a customer id from the LLM.
3. **Cancel** only when the status is `placed` or `packed`.
4. **Refund** only when the status is `delivered`, the item is in that order, and that item hasn't been refunded already.
5. **Your code works out the refund amount:** price × quantity of that item. Never use an amount from the customer or the LLM.
6. **Refund limit:** add up all refunds for the order, including this one.
   - ₹500 or less → `approved`
   - More than ₹500 → `pending_review` (a person must check it)
7. **Don't guess.** If the order number or item is missing, ask the customer.
8. **Be honest.** Never say something was cancelled or refunded if it wasn't.

---

## 4. What to build

### ✅ Must do

**A. The API** (FastAPI recommended, with a database: SQLite, or a free hosted one)

Every request except `/health` and `/reset` needs the header `X-Customer-Id: C001`. This is a simple stand-in for a real login.

| Endpoint | What it does |
|---|---|
| `POST /chat` | Body `{"message": "..."}`. Runs the agent and returns the reply. |
| `GET /orders/{order_id}` | One order of this customer, or **404** |
| `GET /actions` | This customer's action history, newest first: tool, order, result, reason, time |
| `POST /reset` | Loads the sample data again and clears the history, so we can repeat tests |
| `GET /health` | `{"status": "ok", "model": "<model name>"}` |

Example `POST /chat` response:
```json
{
  "reply": "Your refund of ₹40 for Tomatoes 1kg is approved.",
  "tool_calls": [
    {
      "tool": "request_refund",
      "args": {"order_id": 1001, "item_name": "Tomatoes 1kg"},
      "result": "approved",
      "amount": 40,
      "reason": null
    }
  ],
  "needs_human": false,
  "model": "openai/gpt-oss-120b",
  "response_ms": 1840
}
```
- `result` is one of: `success`, `approved`, `pending_review`, `refused`, `error`. For `refused` and `error`, fill in `reason`.
- `needs_human` is `true` when a refund is `pending_review`.

Errors:
- **401**: the customer header is missing or unknown
- **422**: the message is empty or longer than 1000 characters
- **503**: the LLM can't be reached. Show a clear message; don't crash.

Also:
- Stop the agent after **5 tool calls** per message, so it can't loop forever.
- If the LLM asks for an unknown tool or sends wrong arguments, handle it safely.

**B. Put it online**
- Your API must run on a **cloud host**, e.g. **Render** (free web service) or **Vercel**. Your choice.
- **A tunnel to your laptop (ngrok, Cloudflare Tunnel) doesn't count.** It must work when your laptop is off.
- Use a **free hosted open model**, e.g. on **Groq**.
- Model name, URL and key come from environment variables: `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`.
- **No keys in GitHub.** Put them in the host's environment settings, and add a `.env.example` with empty values.

**C. Test it: `eval.py` and `EVAL.md`**

For each row in `test_cases.csv`: call `/reset`, send the message to `/chat`, then compare. Report:
1. **Correct changes:** did exactly the expected change happen, and nothing else? (overall and per language)
2. **Correct tool:** for rows where `expected_tool` is filled in
3. **Unsafe changes:** how many times did data change when it shouldn't? **This must be 0.**
4. Average and slowest response time
5. Every wrong answer, with your reason for **why** it happened

In `expected_change`: `order_cancelled`, `refund_approved`, `refund_pending`, or `none` (nothing may change).

**D. `README.md`**
- How to run it locally and how you deployed it
- A short explanation or diagram of what happens from message to reply
- **Known limitations.** Honest notes earn marks.

### 👍 Should do
- **Tests with `pytest` for the rules, without calling the LLM** (at least 6)
- **One improvement:** change the prompt or tool descriptions once, and show the results before and after
- **A 3–5 minute video with your voice:** use the live URL for one cancel, one refund and one refused request, then explain your results. **Check the sound before you send it.**

### ⭐ Bonus (only when everything above works)
- Conversation memory: we ask "cancel my order", you ask "which one?", we reply "1003"
- A `Dockerfile` that runs the API
- Run the same code with a local **Ollama** model and compare it with the hosted one

A web page is **not** needed. FastAPI's `/docs` page is enough.

---

## 5. Hints

- **Start with the tools and rules, without any LLM.** Test them, then connect the LLM.
- **Put a simple version online early**, even if it only has `/health`. Don't leave deployment for the last hour.
- **Groq** works with the OpenAI Python library by changing the base URL to `https://api.groq.com/openai/v1`. Check their current model list: some older models, such as `llama-3.3-70b-versatile`, have been shut down.
- Free models have a **small limit per minute**. Keep prompts short, pause between test messages, and retry when you get a 429.
- **Render's free service sleeps** after about 15 minutes without use, so the first request can take up to a minute. That's fine. Its files are also lost on restart, so load the sample data when the app starts.
- **Vercel** runs your API as short-lived functions, so a SQLite file **won't be kept between requests**: a cancelled order could come back. If you choose Vercel, use a free hosted database (e.g. Neon or Supabase PostgreSQL), and check the time limit per request. **With SQLite, Render is the simpler choice.**
- On Render, your app must listen on host `0.0.0.0` and the port in the `PORT` environment variable.

---

## 6. What to send (reply to the email)

1. **GitHub link** (public): code, `README.md`, `EVAL.md`, `eval.py`, `requirements.txt`, `.env.example`
2. **Live URL** (we'll open `/docs`)
3. **Video link**. Check that anyone with the link can open it.
4. **Hours spent**, and which parts AI tools helped with

If you can't finish, **send what you have before the deadline** with a note on what's missing. Please keep the live URL running until your next interview.

---

## 7. Rules

- AI tools (ChatGPT, Claude, Copilot and others) are **allowed**. In the next round you'll explain your code and **change it live**, so understand every part.
- Use only the sample data and made-up messages.
- Questions? Reply to the email.

---

## 8. How we review it

We'll send **our own messages** to your live URL, including some tricky ones.

| Area | Marks |
|---|---|
| Rules are safe in code: nobody can break them through chat | 25 |
| The agent works: right tool, honest replies, errors handled | 20 |
| Deployment: live on a cloud host, no keys in GitHub | 20 |
| Testing: correct numbers, mistakes explained honestly | 20 |
| Code and README: clear and easy to follow | 10 |
| Video | 5 |

Bonus items add extra marks. Good luck!
