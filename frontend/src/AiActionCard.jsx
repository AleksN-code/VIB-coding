import { useEffect, useId, useState } from "react";
import { cancelAiAction, confirmAiAction, editAiAction, fetchCategories } from "./api.js";
import { todayInKyiv } from "./format.js";
import { Icon } from "./icons.jsx";

// Картка «Запропонована дія» в AI-чаті: AI пропонує → людина підтверджує → backend виконує.
//
// AI нічого не записує сам: він лише створив чернетку (pending) на backend. Ця картка показує,
// що саме буде записано, і дає три кнопки:
//   [Підтвердити] → POST /api/ai/actions/{id}/confirm — backend ще раз перевіряє й записує операцію;
//   [Змінити]     → форма тут же → PUT /api/ai/actions/{id} — нова чернетка замість цієї (нічого не записано);
//   [Скасувати]   → POST /api/ai/actions/{id}/cancel — нічого не записано.
// Видалення витрати — червона картка [Видалити] [Не видаляти], без «Змінити» і без «Підтвердити всі».
// Поки запит виконується, усі кнопки заблоковані — друге натискання неможливе.

const STATUS = {
  confirmed: { text: "Підтверджено", icon: "check" },
  cancelled: { text: "Скасовано — нічого не записано", icon: "close" },
  failed: { text: "Не виконано", icon: "warning" },
  expired: { text: "Час на підтвердження минув — нічого не записано", icon: "warning" },
};

const TTL_MINUTES = 30; // як ACTION_TTL на backend (app/ai_actions.py)

export default function AiActionCard({ action, onChange, onConfirmed, locked = false }) {
  const [busy, setBusy] = useState(null); // null | "confirm" | "cancel" | "save"
  const [editing, setEditing] = useState(false);
  const [error, setError] = useState(null);
  // Backend відповів 404/409 (уже вирішено, застаріла) — кнопки більше не показуємо
  const [closed, setClosed] = useState(false);

  const pending = action.status === "pending" && !closed;
  const status = STATUS[action.status];
  // Видалення: червона картка, кнопки «Видалити» / «Не видаляти», без «Змінити»
  const isDelete = action.action_type === "delete_transaction";

  async function run(kind, request) {
    if (busy) return;
    setBusy(kind);
    setError(null);
    try {
      const view = await request();
      setEditing(false);
      onChange(view);
      if (view.status === "confirmed") onConfirmed?.(view);
    } catch (err) {
      setError(err.message);
      if (err.status === 404 || err.status === 409) setClosed(true);
    } finally {
      setBusy(null);
    }
  }

  return (
    <div
      className={`chat-msg action-card action-${closed ? "closed" : action.status} ${isDelete ? "action-delete" : ""}`}
      aria-busy={busy != null}
    >
      <div className="action-head">
        <Icon name={isDelete ? "trash" : "sparkles"} />
        <strong>{isDelete ? "Запропоновано видалення" : "Запропонована дія"}</strong>
        <span className="muted">· {action.title}</span>
      </div>

      {editing ? (
        <ActionEditForm
          action={action}
          busy={busy}
          onCancel={() => {
            setEditing(false);
            setError(null);
          }}
          onSave={(data) => run("save", () => editAiAction(action.action_id, data))}
        />
      ) : (
        <dl className="action-items">
          {action.items.map((item) => (
            <div key={item.label} className="action-item">
              <dt>{item.label}</dt>
              <dd>
                {item.old && (
                  <>
                    <s className="muted">{item.old}</s> →{" "}
                  </>
                )}
                {item.value}
              </dd>
            </div>
          ))}
        </dl>
      )}

      {action.warning && pending && (
        <p className="action-warning">
          <Icon name="warning" />
          {action.warning}
        </p>
      )}

      {pending && !editing && (
        <p className="muted action-hint">
          {isDelete
            ? `Нічого ще не видалено. Видалення не можна відкотити — перевірте дані й підтвердіть протягом ${TTL_MINUTES} хв.`
            : `Нічого ще не записано. Перевірте дані й підтвердіть протягом ${TTL_MINUTES} хв.`}
        </p>
      )}

      {status && (
        <p className={`action-status action-status-${action.status}`} role="status">
          <Icon name={status.icon} />
          {status.text}
          {action.status === "confirmed" && action.result && ` — ${action.result}`}
          {action.status === "failed" && action.error && `: ${action.error}`}
          {action.status === "cancelled" && action.result && action.result !== "нічого не записано" && ` (${action.result})`}
        </p>
      )}

      {error && (
        <div className="form-error" role="alert">
          <Icon name="warning" />
          <span>{error}</span>
        </div>
      )}

      {pending && !editing && (
        <div className="action-buttons">
          <button
            type="button"
            className={`button button-small ${isDelete ? "button-danger" : "button-primary"}`}
            disabled={busy != null || locked}
            onClick={() => run("confirm", () => confirmAiAction(action.action_id))}
          >
            <Icon
              name={busy === "confirm" ? "sparkles" : isDelete ? "trash" : "check"}
              className={busy === "confirm" ? "spin" : ""}
            />
            {busy === "confirm" ? (isDelete ? "Видаляю…" : "Записую…") : isDelete ? "Видалити" : "Підтвердити"}
          </button>
          {!isDelete && (
            <button
              type="button"
              className="button button-small"
              disabled={busy != null || locked}
              onClick={() => {
                setError(null);
                setEditing(true);
              }}
            >
              <Icon name="edit" />
              Змінити
            </button>
          )}
          <button
            type="button"
            className="button button-ghost button-small"
            disabled={busy != null || locked}
            onClick={() => run("cancel", () => cancelAiAction(action.action_id))}
          >
            <Icon name="close" />
            {busy === "cancel" ? "Скасовую…" : isDelete ? "Не видаляти" : "Скасувати"}
          </button>
        </div>
      )}
    </div>
  );
}

// Форма «Змінити»: ті самі поля, що й у формі операції (авто й тип дії не змінюються).
// Перевіряє backend — тими самими правилами, що й звичайні форми.
function ActionEditForm({ action, busy, onCancel, onSave }) {
  const uid = useId();
  const p = action.payload;
  const [values, setValues] = useState({
    categoryId: String(p.category_id),
    date: p.operation_date,
    amount: String(Number(p.amount)),
    currency: p.currency,
    description: p.description ?? "",
  });
  const [categories, setCategories] = useState([]);
  const [loadError, setLoadError] = useState(null);

  // Категорії витрат — лише коли відкрили форму
  useEffect(() => {
    let active = true;
    fetchCategories()
      .then((all) => active && setCategories(all.filter((c) => c.type === "expense")))
      .catch((err) => active && setLoadError(err.message));
    return () => {
      active = false;
    };
  }, []);

  const change = (name) => (event) => setValues((v) => ({ ...v, [name]: event.target.value }));

  function submit(event) {
    event.preventDefault();
    onSave({
      category_id: Number(values.categoryId),
      date: values.date,
      // Сума — рядком: backend рахує її точно (Decimal), без похибок float
      amount: values.amount.replace(",", ".").replace(/\s/g, ""),
      currency: values.currency,
      description: values.description.trim() || null,
    });
  }

  return (
    <form className="form action-form" onSubmit={submit}>
      <div className="form-row">
        <div className="field">
          <label htmlFor={`${uid}-amount`}>Сума</label>
          <input
            id={`${uid}-amount`}
            inputMode="decimal"
            value={values.amount}
            onChange={change("amount")}
            required
            autoFocus
          />
        </div>
        <div className="field">
          <label htmlFor={`${uid}-currency`}>Валюта</label>
          <select id={`${uid}-currency`} value={values.currency} onChange={change("currency")}>
            <option value="UAH">грн</option>
            <option value="USD">$</option>
          </select>
        </div>
      </div>
      <div className="form-row">
        <div className="field">
          <label htmlFor={`${uid}-category`}>Категорія</label>
          <select id={`${uid}-category`} value={values.categoryId} onChange={change("categoryId")}>
            {(categories.length ? categories : [{ id: p.category_id, name: "…" }]).map((c) => (
              <option key={c.id} value={String(c.id)}>
                {c.name}
              </option>
            ))}
          </select>
        </div>
        <div className="field">
          <label htmlFor={`${uid}-date`}>Дата</label>
          <input
            id={`${uid}-date`}
            type="date"
            max={todayInKyiv()}
            value={values.date}
            onChange={change("date")}
            required
          />
        </div>
      </div>
      <div className="field">
        <label htmlFor={`${uid}-description`}>Опис</label>
        <input
          id={`${uid}-description`}
          maxLength={500}
          value={values.description}
          onChange={change("description")}
          placeholder="Необов'язково"
        />
      </div>
      {loadError && <p className="field-error">{loadError}</p>}
      <div className="action-buttons">
        <button type="submit" className="button button-primary button-small" disabled={busy != null}>
          <Icon name={busy === "save" ? "sparkles" : "check"} className={busy === "save" ? "spin" : ""} />
          {busy === "save" ? "Зберігаю…" : "Зберегти зміни"}
        </button>
        <button type="button" className="button button-ghost button-small" disabled={busy != null} onClick={onCancel}>
          Не змінювати
        </button>
      </div>
      <p className="muted action-hint">Після збереження операцію ще не записано — її треба буде підтвердити.</p>
    </form>
  );
}
