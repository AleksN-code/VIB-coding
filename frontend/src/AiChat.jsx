import { useEffect, useRef, useState } from "react";
import { sendChatMessage } from "./api.js";
import { Icon } from "./icons.jsx";

// AI-чат під AI-аналізом: питання про витрати, категорії, періоди.
//
// React → POST /api/ai/chat { message, thread_id, car_id } → FastAPI → LangGraph:
//   Gemini + tools, які лише читають з Neon → { answer, thread_id }.
// thread_id видає backend на першому повідомленні; з ним наступні питання продовжують розмову
// (пам'ять розмови — на backend). React тримає thread_id та історію в sessionStorage вкладки:
// перемкнули авто чи оновили сторінку — розмова на місці; закрили вкладку чи вийшли — її немає.
// Ключа Gemini й доступу до бази frontend не має.

const STORAGE_PREFIX = "ai-chat:";
const MAX_CHARS = 1000; // як на backend (app/chat.py)
const MAX_SAVED_MESSAGES = 60;

const SUGGESTIONS = {
  car: ["Які найбільші витрати?", "Скільки витрачено за категоріями?", "Які є ризики?"],
  all: ["Проаналізуй витрати за цей місяць", "Яке авто обійшлося найдорожче?", "Які найбільші витрати?"],
};

const storageKey = (carId) => `${STORAGE_PREFIX}${carId ?? "all"}`;

function loadChat(carId) {
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey(carId)));
    if (saved && Array.isArray(saved.messages)) return saved;
  } catch {
    // пошкоджений запис — просто починаємо нову розмову
  }
  return { threadId: null, messages: [] };
}

// Чи є в цій вкладці розмова про ці авто (тоді чат відкривається одразу)
export function hasSavedChat(carId) {
  return loadChat(carId).messages.length > 0;
}

// Вихід з адмінки — прибрати всі розмови з вкладки
export function clearSavedChats() {
  Object.keys(sessionStorage)
    .filter((key) => key.startsWith(STORAGE_PREFIX))
    .forEach((key) => sessionStorage.removeItem(key));
}

export default function AiChat({ carId = null, title, autoFocus = false }) {
  const [chat, setChat] = useState(() => loadChat(carId)); // { threadId, messages: [{ role, text }] }
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState(null);
  const logRef = useRef(null);
  const inputRef = useRef(null);

  useEffect(() => {
    const saved = { threadId: chat.threadId, messages: chat.messages.slice(-MAX_SAVED_MESSAGES) };
    sessionStorage.setItem(storageKey(carId), JSON.stringify(saved));
  }, [carId, chat]);

  // Нове повідомлення — прокрутити історію донизу
  useEffect(() => {
    const log = logRef.current;
    if (log) log.scrollTop = log.scrollHeight;
  }, [chat.messages.length, sending]);

  // Чат відкрили кнопкою — одразу можна писати
  useEffect(() => {
    if (autoFocus) inputRef.current?.focus();
  }, [autoFocus]);

  async function send(text = input) {
    const message = text.trim();
    if (!message || sending) return; // поки AI відповідає, наступне питання не надсилаємо
    setSending(true);
    setError(null);
    setInput("");
    const sentThread = chat.threadId;
    setChat((c) => ({ ...c, messages: [...c.messages, { role: "user", text: message }] }));
    try {
      const reply = await sendChatMessage({ message, threadId: sentThread, carId });
      // Надсилали thread_id, а backend почав нову розмову — його пам'ять стерлася (перезапуск API)
      const forgotten = reply.new_thread && sentThread != null;
      setChat((c) => ({
        threadId: reply.thread_id,
        messages: [
          ...c.messages,
          ...(forgotten
            ? [{ role: "note", text: "Сервер перезапускався, і AI забув попередні питання — це нова розмова." }]
            : []),
          { role: "assistant", text: reply.answer },
        ],
      }));
    } catch (err) {
      // Питання без відповіді прибираємо з історії й повертаємо в поле — можна надіслати ще раз
      setChat((c) => ({ ...c, messages: c.messages.slice(0, -1) }));
      setInput(message);
      setError(err.message);
    } finally {
      setSending(false);
      inputRef.current?.focus();
    }
  }

  function onKeyDown(event) {
    // Enter — надіслати, Shift+Enter — новий рядок
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault();
      send();
    }
  }

  function startOver() {
    setChat({ threadId: null, messages: [] });
    setError(null);
    setInput("");
    inputRef.current?.focus();
  }

  const empty = chat.messages.length === 0;

  return (
    <div className="ai-chat">
      <div className="ai-chat-head">
        <h4>
          <Icon name="chat" />
          Чат з AI · {title}
        </h4>
        <button
          type="button"
          className="button button-ghost button-small"
          onClick={startOver}
          disabled={sending || empty}
        >
          <Icon name="plus" />
          Нова розмова
        </button>
      </div>

      <div className="chat-log" ref={logRef} aria-live="polite">
        {empty && (
          <div className="chat-empty">
            <p className="muted">
              Запитайте про витрати, категорії чи періоди — AI відповість за даними обліку й пам'ятатиме попередні
              питання цієї розмови.
            </p>
            <div className="chat-suggestions">
              {SUGGESTIONS[carId == null ? "all" : "car"].map((s) => (
                <button key={s} type="button" className="chat-suggestion" onClick={() => send(s)} disabled={sending}>
                  {s}
                </button>
              ))}
            </div>
          </div>
        )}
        {chat.messages.map((m, i) => (
          <div key={i} className={`chat-msg chat-${m.role}`}>
            {m.text}
          </div>
        ))}
        {sending && (
          <div className="chat-msg chat-assistant chat-typing" role="status">
            AI думає…
          </div>
        )}
      </div>

      {error && (
        <div className="form-error" role="alert">
          <Icon name="warning" />
          <span>{error}</span>
        </div>
      )}

      <form
        className="chat-form"
        onSubmit={(event) => {
          event.preventDefault();
          send();
        }}
      >
        <textarea
          ref={inputRef}
          rows={2}
          maxLength={MAX_CHARS}
          value={input}
          onChange={(event) => setInput(event.target.value)}
          onKeyDown={onKeyDown}
          placeholder="Ваше питання… Enter — надіслати, Shift+Enter — новий рядок"
          aria-label="Питання до AI"
        />
        <button type="submit" className="button button-primary" disabled={sending || !input.trim()}>
          <Icon name={sending ? "sparkles" : "send"} className={sending ? "spin" : ""} />
          {sending ? "Чекаю…" : "Надіслати"}
        </button>
      </form>
      <p className="muted chat-hint">
        AI лише читає дані — змінити чи видалити нічого не може. Пам'ятає останні 6 питань розмови. У Google Gemini
        надсилаються назви авто, суми, категорії й описи операцій; VIN та імена власників — ні.
      </p>
    </div>
  );
}
