import { useCallback, useEffect, useState } from "react";
import AiChat, { hasSavedChat } from "./AiChat.jsx";
import { fetchAnalysis, runAnalysis } from "./api.js";
import { formatUah, formatUsd } from "./format.js";
import { CATEGORY_ICON, Icon } from "./icons.jsx";

// AI-аналіз (Gemini) одного авто або всіх авто разом.
//
// React -> FastAPI -> Neon -> Gemini -> structured JSON -> ці картки.
// Під час відкриття сторінки читаємо лише збережений аналіз (GET, без Gemini).
// Новий аналіз запускає тільки кнопка; поки він виконується, кнопка заблокована.
// Кнопка «Чат» відкриває під аналізом AI-чат про ці ж авто (AiChat.jsx); onDataChanged — AI-дію
// підтверджено, операції змінились: App оновлює таблицю, картки авто й підсумки.

const RISK_LEVEL = {
  high: { label: "Високий", className: "risk-high" },
  medium: { label: "Середній", className: "risk-medium" },
  low: { label: "Низький", className: "risk-low" },
};

const formatDateTime = (iso) =>
  new Date(iso).toLocaleString("uk-UA", {
    timeZone: "Europe/Kyiv",
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });

export default function AiAnalysis({ carId = null, title, chatTitle, reloadKey, collapsible = false, onDataChanged }) {
  const [analysis, setAnalysis] = useState(null);
  const [loaded, setLoaded] = useState(false);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState(null);
  // Пояснення, коли backend повернув збережений аналіз замість нового запиту до AI
  const [info, setInfo] = useState(null);
  const [expanded, setExpanded] = useState(!collapsible);
  // Чат під аналізом: одразу відкритий, якщо в цій вкладці вже йде розмова про ці авто
  const [chatOpen, setChatOpen] = useState(() => hasSavedChat(carId));
  const [chatFocus, setChatFocus] = useState(false);

  function toggleChat() {
    setChatFocus(!chatOpen); // відкрили кнопкою — курсор одразу в поле питання
    setChatOpen((open) => !open);
  }

  // Збережений аналіз; після змін даних (reloadKey) — заново, щоб оновити позначку «дані змінилися»
  const loadSaved = useCallback(async () => {
    try {
      setAnalysis(await fetchAnalysis(carId));
    } catch (err) {
      setError(err.message);
    } finally {
      setLoaded(true);
    }
  }, [carId]);

  useEffect(() => {
    loadSaved();
  }, [loadSaved, reloadKey]);

  async function run() {
    if (running) return; // повторне натискання під час аналізу нічого не робить
    setRunning(true);
    setError(null);
    setInfo(null);
    try {
      const result = await runAnalysis(carId);
      setAnalysis(result);
      setExpanded(true);
      if (result.reused) {
        setInfo("Операції не змінилися з останнього аналізу — показано збережений результат, без нового запиту до AI.");
      }
    } catch (err) {
      // Попередній аналіз лишається на екрані, помилка — над ним
      setError(err.message);
    } finally {
      setRunning(false);
    }
  }

  const scopeText = carId == null ? "усіх авто" : "цього авто";

  return (
    <section className="panel ai-panel" aria-busy={running}>
      <div className="ai-head">
        <h3>
          <Icon name="sparkles" className="ai-icon" />
          {title}
        </h3>
        <div className="ai-actions">
          {collapsible && analysis && (
            <button type="button" className="button button-ghost button-small" onClick={() => setExpanded((v) => !v)}>
              {expanded ? "Згорнути" : "Детальніше"}
            </button>
          )}
          <button
            type="button"
            className={`button button-small ${chatOpen ? "is-active" : ""}`}
            onClick={toggleChat}
            aria-expanded={chatOpen}
          >
            <Icon name="chat" />
            {chatOpen ? "Сховати чат" : "Чат"}
          </button>
          <button type="button" className="button button-primary button-small" onClick={run} disabled={running}>
            <Icon name="sparkles" className={running ? "spin" : ""} />
            {running ? "Аналізую…" : analysis ? "Оновити аналіз" : "Запустити AI-аналіз"}
          </button>
        </div>
      </div>

      {running && (
        <p className="ai-running" role="status">
          Gemini аналізує операції {scopeText}. Це може тривати до хвилини.
        </p>
      )}

      {info && (
        <p className="ai-info" role="status">
          <Icon name="check" />
          {info}
        </p>
      )}

      {error && (
        <div className="form-error" role="alert">
          <Icon name="warning" />
          <span>{error}</span>
        </div>
      )}

      {loaded && !analysis && !running && !error && (
        <p className="muted ai-empty">
          Аналізу ще не було. Натисніть «Запустити AI-аналіз» — Gemini підсумує витрати {scopeText}, знайде ризики й
          дасть поради. Марка, модель, суми й описи операцій надсилаються в Google Gemini; VIN та імена власників — ні.
        </p>
      )}

      {analysis && (
        <div className={`ai-result ${running ? "is-dimmed" : ""}`}>
          <p className="ai-summary">{analysis.summary}</p>

          {expanded && (
            <>
              <AiFacts facts={analysis.facts} />

              <div className="ai-grid">
                <div className="ai-block">
                  <h4>Основні категорії витрат</h4>
                  {analysis.categories.length === 0 && <p className="muted">—</p>}
                  <ul className="ai-list">
                    {analysis.categories.map((c) => (
                      <li key={c.name} className="ai-cat">
                        <div className="ai-cat-head">
                          <span className="ai-cat-name">
                            <Icon name={CATEGORY_ICON[c.name] ?? "dot"} className="cat-icon" />
                            {c.name}
                          </span>
                          <span className="ai-cat-sum">
                            {formatUah(c.uah)} · {formatUsd(c.usd)}
                          </span>
                        </div>
                        {/* Частка від усіх витрат — порахована backend-ом, не моделлю */}
                        <div className="ai-bar" aria-label={`${c.share}% витрат`}>
                          <span style={{ width: `${Math.min(100, c.share)}%` }} />
                        </div>
                        <p>
                          <strong>{c.share}%</strong> · {c.comment}
                        </p>
                      </li>
                    ))}
                  </ul>
                </div>

                <div className="ai-block">
                  <h4>Можливі ризики</h4>
                  {analysis.risks.length === 0 && <p className="muted">Суттєвих ризиків не знайдено.</p>}
                  <ul className="ai-list">
                    {analysis.risks.map((r, i) => (
                      <li key={i}>
                        <span className={`risk-badge ${RISK_LEVEL[r.level].className}`}>{RISK_LEVEL[r.level].label}</span>
                        <strong>{r.title}</strong>
                        <p>{r.details}</p>
                      </li>
                    ))}
                  </ul>
                </div>

                <div className="ai-block">
                  <h4>Практичні поради</h4>
                  {analysis.advice.length === 0 && <p className="muted">—</p>}
                  <ul className="ai-list">
                    {analysis.advice.map((a, i) => (
                      <li key={i} className="ai-advice">
                        <Icon name="bulb" className="ai-advice-icon" />
                        <div>
                          <strong>{a.title}</strong>
                          <p>{a.details}</p>
                        </div>
                      </li>
                    ))}
                  </ul>
                </div>
              </div>
            </>
          )}

          <p className="muted ai-meta">
            Аналіз від {formatDateTime(analysis.created_at)} · модель {analysis.model}
            {analysis.prompt_version && ` · prompt ${analysis.prompt_version}`} · суми й частки — з бази, текст — від AI
          </p>
          {analysis.stale && (
            <p className="ai-stale">
              <Icon name="warning" />
              Операції змінилися після цього аналізу — натисніть «Оновити аналіз».
            </p>
          )}
        </div>
      )}

      {chatOpen && <AiChat carId={carId} title={chatTitle} autoFocus={chatFocus} onDataChanged={onDataChanged} />}
    </section>
  );
}

// Цифри, які порахував backend: ціна беззбитковості, чи записано купівлю
function AiFacts({ facts }) {
  const items = [];
  if (facts.break_even) {
    items.push(
      <div key="be" className="ai-fact">
        <Icon name="target" />
        <span>
          Мінімальна ціна продажу, щоб вийти в нуль:{" "}
          <strong>
            {formatUah(facts.break_even.uah)} · {formatUsd(facts.break_even.usd)}
          </strong>
        </span>
      </div>,
    );
  }
  if (facts.profit) {
    const loss = facts.profit.uah < 0;
    items.push(
      <div key="profit" className={`ai-fact ${loss ? "is-loss" : "is-profit"}`}>
        <Icon name={loss ? "loss" : "profit"} />
        <span>
          {facts.cars.length ? "Прибуток по проданих авто" : loss ? "Збиток" : "Прибуток"}:{" "}
          <strong>
            {formatUah(facts.profit.uah)} · {formatUsd(facts.profit.usd)}
          </strong>
        </span>
      </div>,
    );
  }
  if (!facts.has_purchase) {
    const which = facts.cars_without_purchase.length ? `: ${facts.cars_without_purchase.join(", ")}` : "";
    items.push(
      <div key="purchase" className="ai-fact is-warning">
        <Icon name="warning" />
        <span>
          Не записано купівлю авто{which} — витрати й ціна беззбитковості занижені.
        </span>
      </div>,
    );
  }
  return items.length ? <div className="ai-facts">{items}</div> : null;
}
