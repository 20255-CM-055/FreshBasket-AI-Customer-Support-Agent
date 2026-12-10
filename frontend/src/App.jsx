import { useEffect, useRef, useState } from "react";

const CUSTOMERS = [
  { id: "C001", label: "C001 — Ravi" },
  { id: "C002", label: "C002 — Sita" },
  { id: "C003", label: "C003 — Kiran" },
  { id: "C004", label: "C004 — Meena" },
];

const API_BASE = (import.meta.env.VITE_API_BASE_URL || "/api").replace(/\/$/, "");

function createWelcomeMessage() {
  return {
    id: "welcome",
    role: "assistant",
    text: "Welcome to FreshBasket Support! Ask about your orders, cancel placed/packed orders, or request item refunds in English, తెలుగు (Telugu), or Tenglish.",
    toolCalls: [],
    needsHuman: false,
    responseMs: null,
  };
}

function extractErrorMessage(data, fallbackStatus) {
  if (!data) {
    return `Request failed (HTTP ${fallbackStatus}).`;
  }
  if (typeof data.detail === "string") {
    return data.detail;
  }
  if (Array.isArray(data.detail) && data.detail.length > 0) {
    return data.detail.map((item) => item.msg || JSON.stringify(item)).join(" ");
  }
  return `Request failed (HTTP ${fallbackStatus}).`;
}

export default function App() {
  const [customerId, setCustomerId] = useState("C001");
  const [messages, setMessages] = useState([createWelcomeMessage()]);
  const [input, setInput] = useState("");
  const [isSending, setIsSending] = useState(false);
  const [isResetting, setIsResetting] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const messagesEndRef = useRef(null);

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, isSending]);

  async function handleSend(event) {
    event.preventDefault();
    const trimmed = input.trim();
    if (!trimmed || isSending || isResetting) {
      return;
    }

    setError("");
    setNotice("");

    const userMsg = {
      id: `user-${Date.now()}`,
      role: "user",
      customerId,
      text: trimmed,
    };
    setMessages((prev) => [...prev, userMsg]);
    setInput("");
    setIsSending(true);

    try {
      const response = await fetch(`${API_BASE}/chat`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Customer-Id": customerId,
        },
        body: JSON.stringify({ message: trimmed }),
      });

      const data = await response.json().catch(() => null);
      if (!response.ok) {
        setError(extractErrorMessage(data, response.status));
        return;
      }

      const assistantMsg = {
        id: `assistant-${Date.now()}`,
        role: "assistant",
        text: data.reply,
        toolCalls: Array.isArray(data.tool_calls) ? data.tool_calls : [],
        needsHuman: Boolean(data.needs_human),
        responseMs: typeof data.response_ms === "number" ? data.response_ms : null,
      };
      setMessages((prev) => [...prev, assistantMsg]);
    } catch {
      setError(
        "Unable to reach the FreshBasket server. Please check your connection and try again."
      );
    } finally {
      setIsSending(false);
    }
  }

  async function handleReset() {
    if (isSending || isResetting) {
      return;
    }

    setError("");
    setNotice("");
    setIsResetting(true);

    try {
      const response = await fetch(`${API_BASE}/reset`, {
        method: "POST",
      });
      const data = await response.json().catch(() => null);
      if (!response.ok) {
        setError(extractErrorMessage(data, response.status));
        return;
      }

      setMessages([createWelcomeMessage()]);
      setNotice("Demo data reset to sample orders.");
    } catch {
      setError("Failed to reset demo data. Please try again.");
    } finally {
      setIsResetting(false);
    }
  }

  return (
    <div className="page">
      <div className="chat-shell">
        <header className="header">
          <div className="brand">
            <h1>FreshBasket Support</h1>
            <p>AI Order Support · English, Telugu &amp; Tenglish</p>
          </div>

          <div className="controls">
            <label className="customer-select-label" htmlFor="customer-select">
              Customer
              <select
                id="customer-select"
                value={customerId}
                onChange={(e) => {
                  setCustomerId(e.target.value);
                  setError("");
                  setNotice("");
                }}
                disabled={isSending || isResetting}
              >
                {CUSTOMERS.map((c) => (
                  <option key={c.id} value={c.id}>
                    {c.label}
                  </option>
                ))}
              </select>
            </label>

            <button
              type="button"
              className="reset-btn"
              onClick={handleReset}
              disabled={isSending || isResetting}
            >
              {isResetting ? "Resetting..." : "Reset Demo"}
            </button>
          </div>
        </header>

        {notice && (
          <div className="banner banner-notice" role="status">
            {notice}
          </div>
        )}

        {error && (
          <div className="banner banner-error" role="alert">
            {error}
          </div>
        )}

        <main className="messages" aria-live="polite">
          {messages.map((msg) => (
            <div
              key={msg.id}
              className={`message-row ${
                msg.role === "user" ? "message-row-user" : "message-row-assistant"
              }`}
            >
              <div
                className={`bubble ${
                  msg.role === "user" ? "bubble-user" : "bubble-assistant"
                }`}
              >
                <div className="bubble-meta">
                  {msg.role === "user" ? `Customer (${msg.customerId})` : "FreshBasket AI"}
                </div>
                <div className="bubble-text">{msg.text}</div>

                {msg.role === "assistant" &&
                  (msg.toolCalls?.length > 0 || msg.needsHuman || msg.responseMs !== null) && (
                    <div className="bubble-tags">
                      {msg.toolCalls.map((tc, index) => (
                        <span key={`${msg.id}-tc-${index}`} className="tag">
                          {tc.tool}: {tc.result}
                          {tc.amount !== null && tc.amount !== undefined
                            ? ` (₹${tc.amount})`
                            : ""}
                        </span>
                      ))}
                      {msg.needsHuman && (
                        <span className="tag tag-review">Human review required</span>
                      )}
                      {msg.responseMs !== null && (
                        <span className="tag tag-time">{msg.responseMs} ms</span>
                      )}
                    </div>
                  )}
              </div>
            </div>
          ))}

          {isSending && (
            <div className="message-row message-row-assistant">
              <div className="bubble bubble-assistant bubble-loading">
                Assistant is checking your request... (first request may take up to a minute if the free server is waking up)
              </div>
            </div>
          )}

          <div ref={messagesEndRef} />
        </main>

        <form className="composer" onSubmit={handleSend}>
          <input
            type="text"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder="Ask about an order, cancel, or request a refund (max 1000 chars)..."
            maxLength={1000}
            disabled={isSending || isResetting}
            aria-label="Customer message"
          />
          <button
            type="submit"
            className="send-btn"
            disabled={!input.trim() || isSending || isResetting}
          >
            {isSending ? "Sending..." : "Send"}
          </button>
        </form>
      </div>
    </div>
  );
}
