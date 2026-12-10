import { useCallback, useEffect, useId, useRef, useState } from "react";
import {
  AUTH_REQUIRED_EVENT,
  checkTelegramLogin,
  fetchCars,
  fetchCategories,
  fetchMe,
  fetchSummary,
  fetchTransactions,
  fetchUsers,
  deleteCarPhoto,
  uploadCarPhoto,
  login,
  logout,
  startTelegramLogin,
} from "./api.js";
import AiAnalysis from "./AiAnalysis.jsx";
import { clearSavedChats } from "./AiChat.jsx";
import CarForm from "./CarForm.jsx";
import DeleteCarDialog from "./DeleteCarDialog.jsx";
import DeleteTransactionDialog from "./DeleteTransactionDialog.jsx";
import { formatDate, formatKm, formatKmShort, formatRate, formatUah, formatUsd, plural } from "./format.js";
import Modal from "./Modal.jsx";
import { CATEGORY_ICON, Icon } from "./icons.jsx";
import TransactionForm from "./TransactionForm.jsx";

// Скільки операцій на сторінці таблиці
const PAGE_SIZE = 20;

// Фільтри таблиці операцій: backend повертає лише операції обраного типу; дані в базі не змінюються
const FILTERS = [
  { value: "all", label: "Усі" },
  { value: "income", label: "Доходи" },
  { value: "expense", label: "Витрати" },
];

// Обрана вкладка зберігається в адресі (#car-4), щоб після оновлення сторінки лишатися на ній
function carIdFromHash() {
  const match = window.location.hash.match(/^#car-(\d+)$/);
  return match ? Number(match[1]) : null;
}

// Повідомлення після дії («Авто додано») — зникає само через 5 секунд
function useNotice() {
  const [notice, setNotice] = useState(null);
  useEffect(() => {
    if (!notice) return undefined;
    const timer = setTimeout(() => setNotice(null), 5000);
    return () => clearTimeout(timer);
  }, [notice]);
  return [notice, setNotice];
}

function Notice({ text }) {
  return (
    text && (
      <div className="notice" role="status">
        <Icon name="check" />
        {text}
      </div>
    )
  );
}

export default function App() {
  const [status, setStatus] = useState("loading"); // loading | ready | error
  const [error, setError] = useState(null);
  const [summary, setSummary] = useState(null);
  const [cars, setCars] = useState([]);
  const [categories, setCategories] = useState([]);
  const [users, setUsers] = useState([]);
  // Хто увійшов: { user_id, name, is_admin, via } — адміністратор бачить усі авто, користувач — свої
  const [me, setMe] = useState(null);
  const [selectedId, setSelectedId] = useState(carIdFromHash);
  // Вікна для авто: форма (нове або зміна) і підтвердження видалення
  const [carDialog, setCarDialog] = useState(null); // null | { car: null | {...} }
  const [deletingCar, setDeletingCar] = useState(null);
  const [notice, setNotice] = useNotice();
  // true — backend відповів 401: показуємо екран входу замість даних
  const [authRequired, setAuthRequired] = useState(false);
  const [loadedAt, setLoadedAt] = useState(null);
  // Лічильник оновлень: після «Оновити» вкладка авто заново завантажує свої операції
  const [reloadKey, setReloadKey] = useState(0);

  const load = useCallback(async () => {
    setStatus("loading");
    setError(null);
    try {
      const [meData, summaryData, carsData, categoriesData, usersData] = await Promise.all([
        fetchMe(),
        fetchSummary(),
        fetchCars(),
        fetchCategories(),
        fetchUsers(),
      ]);
      setMe(meData);
      setSummary(summaryData);
      setCars(carsData);
      setCategories(categoriesData);
      setUsers(usersData);
      setLoadedAt(new Date());
      setReloadKey((key) => key + 1);
      setStatus("ready");
    } catch (err) {
      setError(err.message);
      setStatus("error");
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    const onHashChange = () => setSelectedId(carIdFromHash());
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);

  // Будь-який запит отримав 401 (немає входу або сесія закінчилась) — показати екран входу
  useEffect(() => {
    const onAuthRequired = () => {
      setCarDialog(null);
      setDeletingCar(null);
      setAuthRequired(true);
    };
    window.addEventListener(AUTH_REQUIRED_EVENT, onAuthRequired);
    return () => window.removeEventListener(AUTH_REQUIRED_EVENT, onAuthRequired);
  }, []);

  async function handleLogout() {
    try {
      await logout();
    } catch {
      // навіть якщо backend недоступний — ховаємо дані й показуємо вхід
    }
    // Розмови з AI-чатом зберігаються у вкладці — після виходу їх не має бути видно
    clearSavedChats();
    setSummary(null);
    setCars([]);
    setUsers([]);
    setMe(null);
    setAuthRequired(true);
  }

  // Адміністратор бачить усі авто всіх користувачів, користувач — лише свої
  const allLabel = me && !me.is_admin ? "ваших авто" : "усіх авто";

  // Якщо в адресі немає авто або такого вже немає — відкриваємо перше
  const selectedCar = cars.find((car) => car.id === selectedId) ?? cars[0] ?? null;

  async function handleCarSaved(saved, isNew) {
    setCarDialog(null);
    setNotice(isNew ? `Авто ${saved.title} додано.` : `Зміни авто ${saved.title} збережено.`);
    await load();
    if (isNew) {
      // Нове авто вже є в списку — відкриваємо його вкладку
      window.location.hash = `car-${saved.id}`;
    }
  }

  function handleCarDeleted(car) {
    setDeletingCar(null);
    const removed = car.transactions_count;
    setNotice(
      removed > 0
        ? `Авто ${car.title} видалено разом з ${plural(removed, "операцією", "операціями", "операціями")}.`
        : `Авто ${car.title} видалено.`,
    );
    // Вкладки видаленого авто більше немає — повертаємось до першого авто
    window.history.replaceState(null, "", window.location.pathname);
    setSelectedId(null);
    load();
  }

  if (authRequired) {
    return (
      <LoginScreen
        onLoggedIn={() => {
          // Новий вхід може бути під іншим акаунтом — розмови AI-чату попереднього не показуємо
          clearSavedChats();
          setAuthRequired(false);
          load();
        }}
      />
    );
  }

  return (
    <div className="page">
      <header className="header">
        <div className="brand">
          <span className="logo" aria-hidden="true">
            <LogoMark />
          </span>
          <div>
            <h1>Car Finance</h1>
            <p className="subtitle">Фінансовий облік по авто</p>
          </div>
        </div>
        {summary && <OverallLine summary={summary} carsCount={cars.length} loadedAt={loadedAt} label={allLabel} />}
        <div className="header-actions">
          {me && (
            <span className="user-chip" title={me.via === "password" ? "Вхід за паролем" : "Вхід через Telegram"}>
              <span className="user-name">{me.name}</span>
              {me.is_admin && <span className="admin-badge">Адміністратор</span>}
            </span>
          )}
          <button className="button" onClick={load} disabled={status === "loading"}>
            <Icon name="refresh" className={status === "loading" ? "spin" : ""} />
            {status === "loading" ? "Оновлення…" : "Оновити"}
          </button>
          <button className="button button-ghost" onClick={handleLogout} title="Вийти з сайту">
            <Icon name="logout" />
            Вийти
          </button>
        </div>
      </header>

      {status === "error" && <ErrorBox message={error} onRetry={load} />}
      {status === "loading" && !summary && <p className="muted">Завантаження даних…</p>}

      <Notice text={notice} />

      {summary && (
        <>
          {cars.length === 0 ? (
            <div className="panel empty">
              <p className="muted">Авто ще немає. Додайте перше авто тут або в Telegram-боті.</p>
              <button type="button" className="button button-primary" onClick={() => setCarDialog({ car: null })}>
                <Icon name="plus" />
                Додати авто
              </button>
            </div>
          ) : (
            <>
              {/* AI-аналіз усіх авто — згорнутий до висновку, щоб не відсувати вкладки */}
              <AiAnalysis
                title={`AI-аналіз ${allLabel}`}
                chatTitle={me && !me.is_admin ? "ваші авто" : "усі авто"}
                reloadKey={reloadKey}
                collapsible
                // AI-дію підтверджено — оновити підсумки, картки авто й таблицю
                onDataChanged={(text) => {
                  setNotice(text);
                  load();
                }}
              />
              <CarTabs cars={cars} selectedId={selectedCar?.id} onAdd={() => setCarDialog({ car: null })} />
              {selectedCar && (
                <CarView
                  key={selectedCar.id}
                  car={selectedCar}
                  cars={cars}
                  categories={categories}
                  reloadKey={reloadKey}
                  // Після зміни даних — заново завантажити загальні цифри, картки авто й таблицю
                  onChanged={load}
                  onEditCar={() => setCarDialog({ car: selectedCar })}
                  onDeleteCar={() => setDeletingCar(selectedCar)}
                />
              )}
            </>
          )}
        </>
      )}

      {carDialog && (
        <CarForm
          car={carDialog.car}
          users={users}
          canChooseOwner={Boolean(me?.is_admin)}
          onClose={() => setCarDialog(null)}
          onSaved={handleCarSaved}
        />
      )}
      {deletingCar && (
        <DeleteCarDialog car={deletingCar} onClose={() => setDeletingCar(null)} onDeleted={handleCarDeleted} />
      )}
    </div>
  );
}

// Як часто сайт питає backend, чи підтверджено вхід у боті
const LOGIN_POLL_MS = 2000;

// Екран входу. Основний спосіб — через Telegram-бота:
//   «Увійти через Telegram» → backend дає посилання й код перевірки → бот: «Підтвердити вхід»
//   → сайт кожні 2 с питає backend і після підтвердження отримує сесію (cookie HttpOnly).
// Запасний — пароль адміністратора (ADMIN_PASSWORD): іде лише в POST /api/login, у браузері не зберігається.
function LoginScreen({ onLoggedIn }) {
  const [showPassword, setShowPassword] = useState(false);
  return (
    <div className="login-page">
      <div className="login-card">
        <span className="logo" aria-hidden="true">
          <LogoMark />
        </span>
        <h1>Car Finance</h1>
        <p className="subtitle">Вхід на сайт</p>

        <TelegramLogin onLoggedIn={onLoggedIn} />

        {showPassword ? (
          <PasswordLogin onLoggedIn={onLoggedIn} />
        ) : (
          <button type="button" className="link-button login-note" onClick={() => setShowPassword(true)}>
            Увійти за паролем адміністратора
          </button>
        )}
      </div>
    </div>
  );
}

function TelegramLogin({ onLoggedIn }) {
  // null — ще не почали; { link, code, until } — чекаємо підтвердження в боті
  const [waiting, setWaiting] = useState(null);
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);
  const finished = useRef(false);

  async function start() {
    setBusy(true);
    setError(null);
    // Вкладку відкриваємо одразу після кліку: інакше браузер може заблокувати її як спливаюче вікно
    const tab = window.open("about:blank", "_blank");
    if (tab) tab.opener = null; // сторінка Telegram не отримає доступу до нашої вкладки
    try {
      const data = await startTelegramLogin();
      finished.current = false;
      setWaiting({ link: data.link, code: data.code, until: Date.now() + data.expires_in * 1000 });
      if (tab) tab.location.href = data.link;
    } catch (err) {
      tab?.close();
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  // Поки чекаємо — кожні 2 с питаємо backend, чи натиснули «Підтвердити вхід» у боті
  useEffect(() => {
    if (!waiting) return undefined;
    const timer = setInterval(async () => {
      if (finished.current) return;
      if (Date.now() > waiting.until) {
        finished.current = true;
        setWaiting(null);
        setError("Час на підтвердження минув. Спробуйте ще раз.");
        return;
      }
      try {
        const result = await checkTelegramLogin();
        if (result.status === "pending" || finished.current) return;
        finished.current = true;
        setWaiting(null);
        if (result.status === "confirmed") {
          onLoggedIn();
        } else {
          setError(result.detail);
        }
      } catch {
        // мережа на мить зникла — спробуємо ще раз через 2 с
      }
    }, LOGIN_POLL_MS);
    return () => clearInterval(timer);
  }, [waiting, onLoggedIn]);

  if (waiting) {
    return (
      <div className="telegram-wait" role="status">
        <p>
          У Telegram відкрийте бота й натисніть <strong>«Підтвердити вхід»</strong>. Бот покаже код — він має збігатися:
        </p>
        <div className="login-code" aria-label={`Код перевірки ${waiting.code}`}>
          {waiting.code}
        </div>
        <p className="muted">Чекаю підтвердження…</p>
        <div className="telegram-wait-actions">
          <a className="button" href={waiting.link} target="_blank" rel="noreferrer">
            <Icon name="send" />
            Відкрити Telegram ще раз
          </a>
          <button
            type="button"
            className="button button-ghost"
            onClick={() => {
              finished.current = true;
              setWaiting(null);
            }}
          >
            Скасувати
          </button>
        </div>
      </div>
    );
  }

  return (
    <>
      {error && (
        <div className="form-error" role="alert">
          <Icon name="warning" />
          <span>{error}</span>
        </div>
      )}
      <button type="button" className="button button-primary login-button" onClick={start} disabled={busy}>
        <Icon name="send" />
        {busy ? "Зачекайте…" : "Увійти через Telegram"}
      </button>
      <p className="muted login-note">
        Вхід підтверджується в нашому Telegram-боті. Ви побачите лише свої авто; адміністратори — усі.
      </p>
    </>
  );
}

function PasswordLogin({ onLoggedIn }) {
  const [password, setPassword] = useState("");
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);
  const inputId = useId();

  async function submit(event) {
    event.preventDefault();
    if (!password) {
      setError("Введіть пароль.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await login(password);
      setPassword("");
      onLoggedIn();
    } catch (err) {
      setError(err.message);
      setBusy(false);
    }
  }

  return (
    <form className="password-login" onSubmit={submit} noValidate>
      <div className="field">
        <label htmlFor={inputId}>Пароль адміністратора</label>
        <input
          id={inputId}
          type="password"
          autoComplete="current-password"
          autoFocus
          value={password}
          aria-invalid={error ? "true" : undefined}
          onChange={(e) => {
            setPassword(e.target.value);
            setError(null);
          }}
        />
      </div>

      {error && (
        <div className="form-error" role="alert">
          <Icon name="warning" />
          <span>{error}</span>
        </div>
      )}

      <button type="submit" className="button login-button" disabled={busy}>
        <Icon name="lock" />
        {busy ? "Перевірка…" : "Увійти за паролем"}
      </button>
      <p className="muted login-note">Запасний вхід: пароль задається у файлі .env — змінна ADMIN_PASSWORD.</p>
    </form>
  );
}

// Загальні цифри по всіх авто — компактні колонки в шапці, поруч із заголовком
function OverallLine({ summary, carsCount, loadedAt, label }) {
  const balanceTone = summary.balance.usd < 0 ? "expense" : "income";
  const heading = label === "ваших авто" ? "Усього по ваших авто" : "Усього по всіх авто";
  return (
    <section className="overall" aria-label={heading}>
      <div className="overall-head">
        {heading}
        {loadedAt && <span className="overall-time"> · оновлено о {loadedAt.toLocaleTimeString("uk-UA")}</span>}
      </div>
      <div className="overall-stats">
        <OverallStat label="Авто" value={carsCount} />
        <OverallStat label="Доходи" tone="income" money={summary.total_income} />
        <OverallStat label="Витрати" tone="expense" money={summary.total_expense} />
        <OverallStat label="Баланс" tone={balanceTone} money={summary.balance} />
      </div>
    </section>
  );
}

// У шапці — лише долари: коротко й рівно. Гривні — у картках авто й у таблиці.
function OverallStat({ label, tone, money, value }) {
  return (
    <div className={`overall-stat ${tone ? `tone-${tone}` : ""}`}>
      <div className="overall-label">{label}</div>
      <div className="overall-value">{money ? formatUsd(money.usd) : value}</div>
    </div>
  );
}

function CarTabs({ cars, selectedId, onAdd }) {
  return (
    <nav className="tabs" aria-label="Авто">
      {cars.map((car) => (
        <a
          key={car.id}
          href={`#car-${car.id}`}
          className={`tab ${car.id === selectedId ? "tab-active" : ""}`}
          aria-current={car.id === selectedId ? "page" : undefined}
          // Повна назва при наведенні — якщо довга назва у вкладці обрізана «…»
          title={car.title}
        >
          <CarImage car={car} className="tab-image" />
          <span className="tab-text">
            <span className="tab-title">
              {car.brand} {car.model}
            </span>
            {/* Рік і пробіг — окремим рядком під назвою, поруч зі статусом */}
            <span className="tab-meta">
              {car.year}
              {car.mileage != null && ` · ${formatKmShort(car.mileage)}`} ·
              <span className={`tab-status ${car.sold ? "is-sold" : "in-work"}`}>
                <Icon name={car.sold ? "sold" : "inWork"} />
                {car.sold ? "Продано" : "В роботі"}
              </span>
            </span>
          </span>
        </a>
      ))}
      <button type="button" className="tab tab-add" onClick={onAdd}>
        <Icon name="plus" />
        Додати авто
      </button>
    </nav>
  );
}

// Неоновий градієнт для SVG-іконок; id унікальний для кожної іконки на сторінці
function NeonGradient({ id }) {
  return (
    <defs>
      <linearGradient id={id} x1="0" y1="1" x2="1" y2="0">
        <stop offset="0" stopColor="#22d3ee" />
        <stop offset="0.55" stopColor="#a78bfa" />
        <stop offset="1" stopColor="#f472b6" />
      </linearGradient>
    </defs>
  );
}

// Логотип: спортивне авто збоку — низький силует, спойлер, довгий капот
// (viewBox вирізає лише авто, тому воно займає всю ширину іконки)
function LogoMark() {
  const id = useId();
  const stroke = `url(#${id})`;
  return (
    <svg viewBox="1 12 46 28" fill="none" width="54" height="54">
      <NeonGradient id={id} />
      {/* кузов: спойлер позаду, низький дах, довгий капот, арки коліс */}
      <path
        d="M6.5 31 H3.8 Q2.8 31 2.8 30 V27.6 L3.2 25.4 L2.6 23.6 L7.6 23.9 L8.2 24.6 Q13 21.6 18.5 20.2 Q23.5 19.2 27.5 20.4 L32.5 23.6 Q39.5 24.3 43.8 25.9 L45.6 27.4 Q46 28.4 45.4 29.6 L44.9 30.4 Q44.5 31 43.7 31 H42 A5.5 5.5 0 0 0 31 31 H17.5 A5.5 5.5 0 0 0 6.5 31 Z"
        stroke={stroke}
        strokeWidth="2.1"
        strokeLinejoin="round"
      />
      {/* бокове скло */}
      <path d="M11.2 24.3 Q15 22 19.3 21.4 Q23.5 20.8 26.9 21.8 L30.3 23.9 Z" stroke={stroke} strokeWidth="1.5" strokeLinejoin="round" />
      {/* фара й лінія боковини */}
      <path d="M41.6 25.7 L44.3 26.8" stroke={stroke} strokeWidth="1.5" strokeLinecap="round" />
      <path d="M18 27.6 Q24.5 26.9 30.8 27.1" stroke={stroke} strokeWidth="1.2" strokeLinecap="round" opacity="0.7" />
      {/* колеса */}
      <circle cx="12" cy="31" r="4" stroke={stroke} strokeWidth="2.1" />
      <circle cx="36.5" cy="31" r="4" stroke={stroke} strokeWidth="2.1" />
      <circle cx="12" cy="31" r="1.2" fill={stroke} />
      <circle cx="36.5" cy="31" r="1.2" fill={stroke} />
    </svg>
  );
}

// Контур авто — коли фото моделі немає
function CarOutline() {
  const id = useId();
  const stroke = `url(#${id})`;
  return (
    <svg viewBox="0 0 64 32" fill="none" className="car-outline">
      <NeonGradient id={id} />
      <path
        d="M5 23.5 V20 Q5 17.5 7.5 16.8 L14 15 L21 9.5 Q23 8 26 8 H38 Q41 8 43.5 10 L49 15 L56 16.5 Q59 17.2 59 20.5 V23.5"
        stroke={stroke}
        strokeWidth="2"
        strokeLinejoin="round"
      />
      <path d="M11 23.5 H5 M21 23.5 H43 M59 23.5 H53" stroke={stroke} strokeWidth="2" strokeLinecap="round" />
      <circle cx="16" cy="23.5" r="4.5" stroke={stroke} strokeWidth="2" />
      <circle cx="48" cy="23.5" r="4.5" stroke={stroke} strokeWidth="2" />
    </svg>
  );
}

// Власне фото авто (з бота чи сайту), а якщо його немає — фото моделі з Вікіпедії
function CarImage({ car, className }) {
  const src = car.photo_url ?? car.image_url;
  // Нова адреса (фото замінили) — нова спроба показати
  return <CarImageInner key={src ?? "none"} src={src} title={car.title} className={className} />;
}

function CarImageInner({ src, title, className }) {
  const [failed, setFailed] = useState(false);
  if (!src || failed) {
    return (
      <span className={`${className} image-placeholder`}>
        <CarOutline />
      </span>
    );
  }
  return <img className={className} src={src} alt={title} loading="lazy" onError={() => setFailed(true)} />;
}

// Кнопки під фото авто: завантажити / замінити / видалити. Фото стискає й очищає backend
function CarPhotoActions({ car, onChanged }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [confirming, setConfirming] = useState(false);
  const inputId = useId();

  async function upload(event) {
    const file = event.target.files?.[0];
    event.target.value = ""; // щоб той самий файл можна було обрати ще раз
    if (!file) return;
    if (!file.type.startsWith("image/")) {
      setError("Оберіть фото (JPEG, PNG або WebP).");
      return;
    }
    if (file.size > 15 * 1024 * 1024) {
      setError("Фото завелике: максимум 15 МБ.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await uploadCarPhoto(car.id, file);
      onChanged();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function remove() {
    setBusy(true);
    setError(null);
    try {
      await deleteCarPhoto(car.id);
      setConfirming(false);
      onChanged();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="photo-actions">
      <div className="photo-buttons">
        {/* Справжня кнопка вибору файлу схована; натискання на підпис відкриває вибір фото */}
        <input
          id={inputId}
          type="file"
          accept="image/jpeg,image/png,image/webp"
          className="visually-hidden"
          onChange={upload}
          disabled={busy}
        />
        <label htmlFor={inputId} className={`button button-ghost button-small ${busy ? "is-disabled" : ""}`}>
          <Icon name="camera" />
          {busy ? "Завантаження…" : car.photo_url ? "Замінити фото" : "Завантажити фото авто"}
        </label>
        {car.photo_url && (
          <button
            type="button"
            className="icon-button icon-button-danger"
            onClick={() => setConfirming(true)}
            disabled={busy}
            aria-label="Видалити фото авто"
            title="Видалити фото"
          >
            <Icon name="trash" />
          </button>
        )}
      </div>
      {error && <p className="field-error">{error}</p>}

      {confirming && (
        <Modal title="Видалити фото авто?" onClose={() => !busy && setConfirming(false)} tone="danger">
          <p className="muted">Знову показуватиметься загальне фото моделі з Вікіпедії — на сайті й у боті.</p>
          <div className="form-actions">
            <button type="button" className="button button-ghost" onClick={() => setConfirming(false)} disabled={busy}>
              Скасувати
            </button>
            <button type="button" className="button button-danger" onClick={remove} disabled={busy}>
              <Icon name="trash" />
              {busy ? "Видалення…" : "Видалити фото"}
            </button>
          </div>
        </Modal>
      )}
    </div>
  );
}

function CarView({ car, cars, categories, reloadKey, onChanged, onEditCar, onDeleteCar }) {
  const [status, setStatus] = useState("loading");
  // Сторінка з backend: { items, total, counts, limit, offset }.
  // null — ще не завантажено; після першого завантаження таблиця лишається видимою під час оновлень
  const [page, setPage] = useState(null);
  const [error, setError] = useState(null);
  // Фільтр і сторінку React лише запам'ятовує й надсилає в запит — рахує їх backend у SQL
  const [filter, setFilter] = useState("all");
  const [offset, setOffset] = useState(0);
  // Відкрите вікно: форма (нова операція або зміна) чи підтвердження видалення
  const [editing, setEditing] = useState(null); // null | { transaction: null | {...} }
  const [deleting, setDeleting] = useState(null); // null | операція
  const [notice, setNotice] = useNotice();

  const load = useCallback(async () => {
    setStatus("loading");
    setError(null);
    try {
      const data = await fetchTransactions({ carId: car.id, type: filter, limit: PAGE_SIZE, offset });
      // Сторінка спорожніла (видалили її останню операцію) — переходимо на останню наявну
      if (data.items.length === 0 && data.total > 0 && offset > 0) {
        setOffset(Math.floor((data.total - 1) / PAGE_SIZE) * PAGE_SIZE);
        return;
      }
      setPage(data);
      setStatus("ready");
    } catch (err) {
      setError(err.message);
      setStatus("error");
    }
  }, [car.id, filter, offset]);

  useEffect(() => {
    load();
  }, [load, reloadKey]);

  function handleSaved(saved) {
    const isNew = editing.transaction == null;
    setEditing(null);
    let text = isNew ? "Операцію додано." : "Зміни збережено.";
    if (saved.car_id !== car.id) text += ` Операцію перенесено на ${saved.car}.`;
    setNotice(text);
    onChanged();
  }

  function handleDeleted(deleted) {
    setDeleting(null);
    setNotice(deleted.type === "income" ? "Продаж видалено — авто знову в роботі." : "Операцію видалено.");
    onChanged();
  }

  // Лічильники на кнопках — з бази (COUNT по всіх операціях авто), а не з уже завантаженої сторінки
  const counts = page?.counts ?? { all: 0, income: 0, expense: 0 };

  function changeFilter(value) {
    setFilter(value);
    setOffset(0); // новий фільтр — з першої сторінки
  }

  return (
    <section className="car">
      <div className="car-head">
        <figure className="car-photo">
          <CarImage car={car} className="car-image" />
          {car.photo_url ? (
            <figcaption>Фото авто</figcaption>
          ) : (
            car.image_page_url && (
              <figcaption>
                Фото моделі:{" "}
                <a href={car.image_page_url} target="_blank" rel="noreferrer">
                  Вікіпедія — {car.image_page_title}
                </a>
              </figcaption>
            )
          )}
          <CarPhotoActions car={car} onChanged={onChanged} />
        </figure>
        <div className="car-info">
          {/* Назва, рік і пробіг — поруч */}
          <h2>
            {car.title}
            {car.mileage != null && <span className="car-mileage"> · {formatKm(car.mileage)}</span>}
          </h2>
          {car.vin && <p className="muted">VIN: {car.vin}</p>}
          <p className="muted">Власник: {car.owner}</p>
          <p className={`car-status ${car.sold ? "is-sold" : "in-work"}`}>
            <Icon name={car.sold ? "sold" : "inWork"} />
            {car.sold ? `Продано ${formatDate(car.sale_date)}` : "В роботі — ще не продано"}
          </p>
          <p className="muted">Операцій: {car.transactions_count}</p>
          <div className="car-actions">
            <button type="button" className="button button-ghost button-small" onClick={onEditCar}>
              <Icon name="edit" />
              Змінити авто
            </button>
            <button type="button" className="button button-danger button-small" onClick={onDeleteCar}>
              <Icon name="trash" />
              Видалити авто
            </button>
          </div>
        </div>
      </div>

      <div className="cards">
        <SummaryCard title="Витрати" icon="expense" tone="expense" money={car.expenses} />
        <SummaryCard
          title="Дохід"
          icon="income"
          tone="income"
          money={car.sold ? car.income : null}
          placeholder="ще не продано"
        />
        <SummaryCard
          title={car.profit && car.profit.uah < 0 ? "Збиток" : "Прибуток"}
          icon={car.profit && car.profit.uah < 0 ? "loss" : "profit"}
          tone={car.profit && car.profit.uah < 0 ? "expense" : "income"}
          money={car.profit}
          placeholder="буде після продажу"
          hint="дохід − витрати"
        />
      </div>

      <AiAnalysis
        carId={car.id}
        title={`AI-аналіз · ${car.title}`}
        chatTitle={car.title}
        reloadKey={reloadKey}
        onDataChanged={(text) => {
          setNotice(text);
          onChanged();
        }}
      />

      <div className="panel">
        <div className="panel-head">
          <h3>
            Операції
            {status === "loading" && <span className="muted loading-note"> · завантаження…</span>}
          </h3>
          <div className="panel-tools">
            <div className="filters" role="group" aria-label="Показати операції">
              {FILTERS.map((f) => (
                <button
                  key={f.value}
                  type="button"
                  className={`filter filter-${f.value} ${filter === f.value ? "is-active" : ""}`}
                  aria-pressed={filter === f.value}
                  onClick={() => changeFilter(f.value)}
                >
                  {f.label}
                  <span className="filter-count">{counts[f.value]}</span>
                </button>
              ))}
            </div>
            <button type="button" className="button button-primary" onClick={() => setEditing({ transaction: null })}>
              <Icon name="plus" />
              Додати операцію
            </button>
          </div>
        </div>

        <Notice text={notice} />
        {status === "error" && <ErrorBox message={error} onRetry={load} />}
        {page && status !== "error" && (
          <>
            <TransactionsTable
              transactions={page.items}
              totalCount={page.counts.all}
              filter={filter}
              onEdit={(t) => setEditing({ transaction: t })}
              onDelete={setDeleting}
            />
            <Pagination page={page} disabled={status === "loading"} onChange={setOffset} />
          </>
        )}
      </div>

      {editing && (
        <TransactionForm
          car={car}
          cars={cars}
          categories={categories}
          transaction={editing.transaction}
          onClose={() => setEditing(null)}
          onSaved={handleSaved}
        />
      )}
      {deleting && (
        <DeleteTransactionDialog transaction={deleting} onClose={() => setDeleting(null)} onDeleted={handleDeleted} />
      )}
    </section>
  );
}

function SummaryCard({ title, icon, tone, money, placeholder, hint }) {
  return (
    <div className={`card ${money ? `card-${tone}` : ""}`}>
      <div className="card-title">
        <Icon name={icon} className="card-icon" />
        {title}
        {hint && <span className="card-hint">{hint}</span>}
      </div>
      {money ? (
        <>
          <div className="card-uah">{formatUah(money.uah)}</div>
          <div className="card-usd">{formatUsd(money.usd)}</div>
        </>
      ) : (
        <div className="card-empty">{placeholder}</div>
      )}
    </div>
  );
}

// Сторінки операцій: «1–20 з 45», кнопки «Новіші / Старіші». Лише просять іншу сторінку в backend.
function Pagination({ page, disabled, onChange }) {
  const { total, limit, offset, items } = page;
  if (total <= limit) return null;
  return (
    <nav className="pagination" aria-label="Сторінки операцій">
      <button
        type="button"
        className="button button-ghost button-small"
        disabled={disabled || offset === 0}
        onClick={() => onChange(Math.max(0, offset - limit))}
      >
        ← Новіші
      </button>
      <span className="muted pagination-info">
        {offset + 1}–{offset + items.length} з {total}
      </span>
      <button
        type="button"
        className="button button-ghost button-small"
        disabled={disabled || offset + limit >= total}
        onClick={() => onChange(offset + limit)}
      >
        Старіші →
      </button>
    </nav>
  );
}

const EMPTY_FILTER_TEXT = {
  income: "Доходів по цьому авто немає — авто ще не продано.",
  expense: "Витрат по цьому авто ще немає.",
};

function TransactionsTable({ transactions, totalCount, filter, onEdit, onDelete }) {
  if (totalCount === 0) {
    return (
      <p className="muted empty">
        Операцій по цьому авто ще немає. Додайте першу кнопкою «Додати операцію» або в Telegram-боті.
      </p>
    );
  }
  if (transactions.length === 0) {
    return <p className="muted empty">{EMPTY_FILTER_TEXT[filter]}</p>;
  }

  return (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Дата</th>
            <th>Тип</th>
            <th className="num">Сума, грн</th>
            <th className="num">Сума, $</th>
            <th>Категорія</th>
            <th>Опис</th>
            <th className="actions-col">
              <span className="visually-hidden">Дії</span>
            </th>
          </tr>
        </thead>
        <tbody>
          {transactions.map((t) => (
            <tr key={t.id}>
              <td className="nowrap">{formatDate(t.date)}</td>
              <td>
                <span className={`badge badge-${t.type}`}>{t.type === "income" ? "Дохід" : "Витрата"}</span>
              </td>
              {/* Валюту, в якій ввели суму (у боті чи тут), виділено жирним */}
              <td className={`num nowrap ${t.currency === "UAH" ? "entered" : ""}`}>{formatUah(t.amount_uah)}</td>
              <td
                className={`num nowrap ${t.currency === "USD" ? "entered" : ""}`}
                title={`Курс НБУ на ${formatDate(t.date)}: ${formatRate(t.usd_rate)} грн за $1`}
              >
                {formatUsd(t.amount_usd)}
              </td>
              <td className="nowrap category">
                <Icon name={CATEGORY_ICON[t.category] ?? "dot"} className={`cat-icon cat-${t.type}`} />
                {t.category}
              </td>
              <td className="description">{t.description ?? <span className="muted">—</span>}</td>
              <td className="actions">
                <button
                  type="button"
                  className="icon-button"
                  onClick={() => onEdit(t)}
                  aria-label={`Змінити операцію від ${formatDate(t.date)}: ${t.category}`}
                  title="Змінити"
                >
                  <Icon name="edit" />
                </button>
                <button
                  type="button"
                  className="icon-button icon-button-danger"
                  onClick={() => onDelete(t)}
                  aria-label={`Видалити операцію від ${formatDate(t.date)}: ${t.category}`}
                  title="Видалити"
                >
                  <Icon name="trash" />
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="muted note">
        Жирним — валюта, в якій ввели суму. Наведіть на суму в $, щоб побачити курс НБУ.
      </p>
    </div>
  );
}

function ErrorBox({ message, onRetry }) {
  return (
    <div className="error" role="alert">
      <strong>
        <Icon name="warning" />
        Не вдалося отримати дані
      </strong>
      <p>{message}</p>
      <p className="muted">Перевірте:</p>
      <ul>
        <li>
          чи запущений backend: <code>docker compose ps</code> — сервіс <code>api</code> має бути <code>running</code>;
        </li>
        <li>
          чи відкривається <a href="http://localhost:8000/api/health">localhost:8000/api/health</a>;
        </li>
        <li>
          логи backend: <code>docker compose logs api</code>.
        </li>
      </ul>
      <button className="button" onClick={onRetry}>
        Спробувати ще раз
      </button>
    </div>
  );
}
