// Усі дані адмінка бере й змінює тільки через backend API — до бази напряму не звертається.
// Локально запит іде на ту саму адресу, що й сторінка (/api/...), а Vite пересилає його на FastAPI.
// На Render сайт і API на одній адресі (api/render_app.py), тож /api/... працює так само.
// VITE_API_BASE_URL — лише якщо колись API буде на іншій адресі.
const API_BASE = import.meta.env.VITE_API_BASE_URL ?? "";

// Подія «потрібно увійти»: backend відповів 401 (немає сесії або вона закінчилась).
// App слухає її й показує екран входу.
export const AUTH_REQUIRED_EVENT = "admin-auth-required";

// Помилка запиту: message — текст для людини, status — HTTP-код (0 — немає з'єднання)
export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

async function request(method, path, body) {
  // Файл (фото) — як FormData: браузер сам поставить потрібний Content-Type
  const isForm = body instanceof FormData;
  let response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      method,
      headers: body === undefined || isForm ? undefined : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : isForm ? body : JSON.stringify(body),
    });
  } catch {
    throw new ApiError("Немає з'єднання з backend API.", 0);
  }

  // 204 No Content — успішне видалення, вхід чи вихід: тіла відповіді немає
  if (response.status === 204) {
    return null;
  }

  // Сесії немає або вона закінчилась — показати екран входу (неправильний пароль при вході — не те)
  if (response.status === 401 && path !== "/api/login") {
    window.dispatchEvent(new Event(AUTH_REQUIRED_EVENT));
  }

  const isJson = response.headers.get("content-type")?.includes("application/json");
  if (!response.ok) {
    if (!isJson) {
      // Так відповідає проксі Vite, коли контейнер API зупинений або ще не запустився
      throw new ApiError(`Backend API не відповідає (HTTP ${response.status}).`, response.status);
    }
    // Backend пояснює помилку українською в полі detail — показуємо її як є
    const data = await response.json();
    const detail = typeof data.detail === "string" ? data.detail : `API повернув помилку ${response.status}.`;
    throw new ApiError(detail, response.status);
  }
  if (!isJson) {
    throw new ApiError(`API повернув не JSON за адресою ${path}.`, response.status);
  }
  return response.json();
}

// ---- Вхід ----
// Сесію backend зберігає в cookie з HttpOnly: JavaScript її не бачить і не зберігає пароль —
// браузер сам додає cookie до кожного запиту на /api.
export const login = (password) => request("POST", "/api/login", { password });
export const logout = () => request("POST", "/api/logout");
// Вхід через Telegram: { link, code, expires_in } → відкрити link, у боті «Підтвердити вхід»
export const startTelegramLogin = () => request("POST", "/api/login/telegram");
// { status: pending | confirmed | rejected | expired | used | unknown, detail }
export const checkTelegramLogin = () => request("GET", "/api/login/telegram");
// Хто увійшов: { user_id, name, is_admin, via }
export const fetchMe = () => request("GET", "/api/me");

// ---- Читання ----
export const fetchSummary = () => request("GET", "/api/summary");
export const fetchCars = () => request("GET", "/api/cars");
export const fetchCategories = () => request("GET", "/api/categories");
export const fetchUsers = () => request("GET", "/api/users");
// Одна сторінка операцій: фільтр і сторінки рахує backend у SQL.
// Відповідь: { items, total, counts: { all, income, expense }, limit, offset }
export function fetchTransactions({ carId, type, limit = 20, offset = 0 } = {}) {
  const params = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  if (carId != null) params.set("car_id", String(carId));
  if (type && type !== "all") params.set("type", type);
  return request("GET", `/api/transactions?${params}`);
}

// ---- Зміни: React-форма → API → перевірка → SQLAlchemy → Neon ----
// data: { car_id, type, category_id, date, amount, currency, description }
export const createTransaction = (data) => request("POST", "/api/transactions", data);
export const updateTransaction = (id, data) => request("PUT", `/api/transactions/${encodeURIComponent(id)}`, data);
export const deleteTransaction = (id) => request("DELETE", `/api/transactions/${encodeURIComponent(id)}`);

// ---- AI-аналіз (Gemini викликає лише backend; ключа frontend не знає) ----
// carId = null — аналіз усіх авто разом
const carQuery = (carId) => (carId == null ? "" : `?car_id=${encodeURIComponent(carId)}`);
// Останній збережений аналіз — без запиту до Gemini; null — аналізу ще не було
export const fetchAnalysis = (carId) => request("GET", `/api/ai/analysis${carQuery(carId)}`);
// Новий аналіз — лише за натисканням кнопки
export const runAnalysis = (carId) =>
  request("POST", "/api/ai/analyze-transactions", carId == null ? {} : { car_id: carId });

// ---- AI-чат з пам'яттю (LangGraph на backend) ----
// Перше повідомлення — без threadId: backend створить розмову й поверне thread_id.
// Відповідь: { answer, thread_id, new_thread, model, action }
// action — запропонована AI дія (чернетка): показати картку з кнопками; без «Підтвердити» нічого не записано
export const sendChatMessage = ({ message, threadId = null, carId = null }) =>
  request("POST", "/api/ai/chat", { message, thread_id: threadId, car_id: carId });

// ---- Дії, запропоновані AI: людина підтверджує → backend перевіряє й виконує ----
const actionPath = (id) => `/api/ai/actions/${encodeURIComponent(id)}`;
export const confirmAiAction = (id) => request("POST", `${actionPath(id)}/confirm`);
export const cancelAiAction = (id) => request("POST", `${actionPath(id)}/cancel`);
// Форма «Змінити»: { category_id, date, amount, currency, description } → нова чернетка (ще не записано)
export const editAiAction = (id, data) => request("PUT", actionPath(id), data);

// data: { owner_id, brand, model, year, vin }
export const createCar = (data) => request("POST", "/api/cars", data);
export const updateCar = (id, data) => request("PUT", `/api/cars/${encodeURIComponent(id)}`, data);
// Разом з усіма операціями авто
export const deleteCar = (id) => request("DELETE", `/api/cars/${encodeURIComponent(id)}`);

// Фото авто: backend стискає його й прибирає службові дані (геолокацію); одне фото на авто
export function uploadCarPhoto(carId, file) {
  const form = new FormData();
  form.append("photo", file);
  return request("PUT", `/api/cars/${encodeURIComponent(carId)}/photo`, form);
}
export const deleteCarPhoto = (carId) => request("DELETE", `/api/cars/${encodeURIComponent(carId)}/photo`);
