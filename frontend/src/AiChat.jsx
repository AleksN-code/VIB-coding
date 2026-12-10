import { Fragment, useEffect, useRef, useState } from "react";
import AiActionCard from "./AiActionCard.jsx";
import { cancelAiAction, confirmAiAction, sendChatMessage } from "./api.js";
import { Icon } from "./icons.jsx";

// AI-чат під AI-аналізом: питання про витрати, категорії, періоди — і пропозиції змін.
//
// React → POST /api/ai/chat { message, thread_id, car_id } → FastAPI → LangGraph:
//   Gemini + tools, які читають з Neon → { answer, thread_id }.
// Якщо AI запропонував дію (нова витрата, зміна витрати), відповідь має action — чернетку.
// Тоді замість тексту показуємо картку AiActionCard: записує backend лише після «Підтвердити».
// thread_id видає backend на першому повідомленні; з ним наступні питання продовжують розмову
// (пам'ять розмови — на backend). React тримає thread_id та історію в sessionStorage вкладки:
// перемкнули авто чи оновили сторінку — розмова на місці; закрили вкладку чи вийшли — її немає.
// Ключа Gemini й доступу до бази frontend не має.

const STORAGE_PREFIX = "ai-chat:";
const MAX_CHARS = 1000; // як на backend (app/chat.py)
const MAX_SAVED_MESSAGES = 60;

const SUGGESTIONS = {
  car: ["Які найбільші витрати?", "Скільки витрачено за категоріями?", "Які є ризики?", "Додай витрату 1500 грн на мийку"],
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

// AI запропонував нову дію — попередня чернетка на backend уже скасована; позначаємо її картку
const REPLACED = { status: "cancelled", result: "замінено новою пропозицією" };

export default function AiChat({ carId = null, title, autoFocus = false, onDataChanged }) {
  // { threadId, messages: [{ role: "user" | "assistant" | "note", text } | { role: "action", action }] }
  const [chat, setChat] = useState(() => loadChat(carId));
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
      const actions = reply.actions ?? [];
      const batch = Date.now(); // картки однієї відповіді — для «Підтвердити всі»
      setChat((c) => ({
        threadId: reply.thread_id,
        messages: [
          ...(actions.length
            ? c.messages.map((m) =>
                m.role === "action" && m.action.status === "pending" ? { ...m, action: { ...m.action, ...REPLACED } } : m,
              )
            : c.messages),
          ...(forgotten
            ? [{ role: "note", text: "Сервер перезапускався, і AI забув попередні питання — це нова розмова." }]
            : []),
          // Пропозиції дій — картки з точними даними з backend (текст AI переказував би те саме);
          // кілька — коли витрату пропонують на кожне з кількох авто
          ...(actions.length
            ? actions.map((action) => ({ role: "action", action, batch }))
            : [{ role: "assistant", text: reply.answer }]),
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

  // Картка дії змінилась: рішення людини або нова чернетка після «Змінити»
  function updateAction(actionId, view) {
    setChat((c) => ({
      ...c,
      messages: c.messages.map((m) =>
        m.role === "action" && m.action.action_id === actionId ? { ...m, action: view } : m,
      ),
    }));
  }

  // «Підтвердити всі» / «Скасувати всі»: те саме, що натиснути кнопку на кожній картці по черзі.
  // Кожна дія перевіряється й записується окремо: одна не вдалася — інші однаково виконуються.
  const [batchBusy, setBatchBusy] = useState(null); // null | номер batch, який зараз виконується

  async function decideAll(batch, confirm) {
    if (batchBusy != null) return;
    setBatchBusy(batch);
    const ids = chat.messages
      .filter((m) => m.role === "action" && m.batch === batch && m.action.status === "pending" && !isDelete(m))
      .map((m) => m.action.action_id);
    let confirmed = 0;
    for (const id of ids) {
      try {
        const view = await (confirm ? confirmAiAction(id) : cancelAiAction(id));
        updateAction(id, view);
        if (view.status === "confirmed") confirmed += 1;
      } catch (err) {
        // уже вирішено чи застаріла — показуємо причину на картці, решту виконуємо далі
        updateAction(id, { ...actionById(id), status: "failed", error: err.message });
      }
    }
    setBatchBusy(null);
    if (confirmed) onDataChanged?.(`AI-дії підтверджено: записано ${confirmed} з ${ids.length}.`);
  }

  function actionById(id) {
    return chat.messages.find((m) => m.role === "action" && m.action.action_id === id)?.action;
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
        {chat.messages.map((m, i) =>
          m.role === "action" ? (
            <Fragment key={i}>
              <AiActionCard
                action={m.action}
                locked={batchBusy != null && batchBusy === m.batch}
                onChange={(view) => updateAction(m.action.action_id, view)}
                // Операцію записано — оновити таблицю, картки авто й підсумки
                onConfirmed={(view) => onDataChanged?.(`AI-дію підтверджено: ${view.result}.`)}
              />
              {/* Після останньої картки відповіді з кількома діями — вирішити всі разом */}
              {chat.messages[i + 1]?.batch !== m.batch && (
                <BatchButtons
                  messages={chat.messages.filter((x) => x.role === "action" && x.batch === m.batch && !isDelete(x))}
                  busy={batchBusy === m.batch}
                  disabled={batchBusy != null}
                  onDecide={(confirm) => decideAll(m.batch, confirm)}
                />
              )}
            </Fragment>
          ) : (
            <div key={i} className={`chat-msg chat-${m.role}`}>
              {m.text}
            </div>
          ),
        )}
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
        AI може запропонувати нову витрату, зміну чи видалення витрати — виконується лише після вашої кнопки на картці.
        Продаж і авто AI не чіпає. Пам'ятає останні 6 питань розмови. У Google Gemini надсилаються назви авто, суми,
        категорії й описи операцій; VIN та імена власників — ні.
      </p>
    </div>
  );
}

// Під картками однієї відповіді з кількома діями: «Підтвердити всі» / «Скасувати всі»
function BatchButtons({ messages, busy, disabled, onDecide }) {
  const pending = messages.filter((m) => m.action.status === "pending").length;
  if (messages.length < 2 || pending < 2) return null;
  return (
    <div className="action-batch">
      <span className="muted">Нічого ще не записано. Кожну картку можна вирішити окремо або всі {pending} разом:</span>
      <div className="action-buttons">
        <button type="button" className="button button-primary button-small" disabled={disabled} onClick={() => onDecide(true)}>
          <Icon name={busy ? "sparkles" : "check"} className={busy ? "spin" : ""} />
          {busy ? "Виконую…" : `Підтвердити всі (${pending})`}
        </button>
        <button type="button" className="button button-ghost button-small" disabled={disabled} onClick={() => onDecide(false)}>
          <Icon name="close" />
          Скасувати всі
        </button>
      </div>
    </div>
  );
}

// Видалення в «Підтвердити всі» не входять — кожне людина підтверджує окремо на картці
function isDelete(message) {
  return message.action.action_type === "delete_transaction";
}
