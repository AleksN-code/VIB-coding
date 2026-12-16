# Розгортання на Render

Сайт, API і Telegram-бот працюють в інтернеті як **один Web Service на Render** (безкоштовний тариф):

**https://car-finance.pp.ua** — власний домен ([domain.md](domain.md)); технічна адреса Render — `https://car-finance-dccw.onrender.com` (браузер перекидається з неї на домен).

Локальна розробка — як і раніше, через `docker compose` (README). Цей документ — про версію в інтернеті.

## Архітектура

Раніше (лише на ПК):

```
React (Vite, :5173) → FastAPI (:8000) → Neon DB → Gemini
Telegram ⇄ бот (окремий контейнер, polling)
```

Тепер (Render):

```
GitHub (main) → Render → Dockerfile.render → контейнер → FastAPI: API + React + бот → Neon DB, Gemini
                                                ↑ HTTPS-адреса *.onrender.com
                                      браузер і Telegram (webhook)
```

```mermaid
flowchart LR
    GH[GitHub, гілка main] -->|merge → автодеплой| R[Render: збирання Dockerfile.render]
    R --> C[Контейнер: uvicorn api.render_app:app]
    B[Браузер] -->|HTTPS| C
    T[Telegram] -->|HTTPS webhook| C
    C -->|SQL| N[(Neon PostgreSQL)]
    C -->|AI| G[Gemini API]
```

Один контейнер робить усе:

| Частина | Локально | На Render |
|---|---|---|
| React | Vite dev-сервер, `:5173`, пересилає `/api` на FastAPI | зібраний заздалегідь (`npm run build`), віддає сам FastAPI |
| API | `uvicorn api.main:app`, `:8000` | `uvicorn api.render_app:app` на порту `$PORT` |
| Бот | окремий контейнер, сам питає Telegram (polling) | у тому ж процесі; Telegram надсилає повідомлення на сайт (webhook) |
| Міграції | окремий сервіс `migrate` | `alembic upgrade head` перед стартом сервера |
| Адреса | `http://localhost`, лише цей ПК | `https://car-finance.pp.ua` (власний домен) і технічна `https://car-finance-dccw.onrender.com`, для всіх |

Чому бот теж на Render: вхід на сайт підтверджується в боті — якщо бот лише на ПК, при вимкненому ПК на сайт не увійти. Чому webhook, а не polling: безкоштовний Render «засинає» без запитів, і бот, що сам опитує Telegram, зупинився б разом із ним. Запит від Telegram, навпаки, «будить» сервіс.

## Файли

| Файл | Що робить |
|---|---|
| [Dockerfile.render](../Dockerfile.render) | 1) Node: `npm ci`, `npm run build` → `frontend/dist`; 2) Python: `requirements.txt`, код `app/`, `api/`, міграції й лише зібраний React. Запуск не від root |
| [api/render_app.py](../api/render_app.py) | бере API з `api/main.py` і додає React: `/api/...` — API, `/assets/...` — JS і CSS, будь-яка інша адреса — `index.html`. Заголовки безпеки, кеш |
| [app/telegram_webhook.py](../app/telegram_webhook.py) | бот через webhook: реєстрація адреси в Telegram при старті, перевірка секретного заголовка, обробка у фоні; команди `status` / `off` |
| [.dockerignore](../.dockerignore) | в образ не потрапляють `.env` і його копії, `node_modules`, старий `dist`, Git, документація |
| [api/main.py](../api/main.py) | режим `APP_ENV=production` (див. нижче), endpoint `/api/telegram/webhook` |

`Dockerfile` і `docker-compose.yml` — для локальної розробки, на Render не використовуються.

## Налаштування Render

**New → Web Service** → репозиторій `VIB-coding`:

| Поле | Значення |
|---|---|
| Language | `Docker` |
| Branch | `main` |
| Region | той самий, що в бази Neon (менша затримка запитів до бази) |
| Root Directory | порожньо |
| Dockerfile Path | `./Dockerfile.render` (не `./Dockerfile` — то образ для ПК) |
| Docker Build Context | `.` |
| Docker Command, Pre-Deploy Command | порожньо — команда запуску й міграції вже в `Dockerfile.render` |
| Instance Type | Free |
| Health Check Path | `/api/ping` (без бази — Render смикає його кожні 5 с; див. [maintenance.md](maintenance.md#будильник-сервер-не-спить-база-спить)) |
| Auto-Deploy | After CI Checks Pass — merge у `main` оновлює сайт після зеленого CI |

## Змінні середовища (Environment)

Задаються в Render → сервіс → **Environment**. У Git їх немає; назви — ті самі, що в `.env.example` і коді.

| Змінна | Секрет | Навіщо |
|---|---|---|
| `DATABASE_URL` | так | підключення до Neon |
| `BOT_TOKEN` | так | Telegram-бот; з нього ж обчислюється секрет webhook |
| `GEMINI_API_KEY` | так | AI-аналіз і AI-чат |
| `ADMIN_PASSWORD` | так | запасний вхід адміністратора й ключ підпису сесій. **На Render — щонайменше 16 символів**, інакше вхід закрито |
| `ADMIN_TELEGRAM_IDS` | ні | Telegram id адміністраторів через кому |
| `BOT_USERNAME` | ні | ім'я бота для посилання «Увійти через Telegram» |
| `APP_ENV` | ні | `production` (вже задано в `Dockerfile.render`; у Render — для наочності) |
| `CANONICAL_HOST` | ні | `car-finance.pp.ua` — основна адреса: браузер з `www` і `*.onrender.com` перекидається на неї. Не задано — без перенаправлення ([domain.md](domain.md#одна-адреса-canonical_host)) |

Render задає сам: `PORT` (порт, на якому слухати; 10000) і `RENDER_EXTERNAL_URL` (HTTPS-адреса сайту — за нею бот реєструє webhook). `GEMINI_MODEL` і `GEMINI_FALLBACK_MODELS` — необов'язкові, в коді є значення за замовчуванням.

У Render значення вписується як є, **без лапок**. У локальному `.env` значення із символом `$` треба брати в одинарні лапки (`'...'`) — див. [типові помилки](#типові-помилки).

### Що вмикає `APP_ENV=production`

- cookie входу — лише через HTTPS (`Secure`);
- опис API (`/docs`, `/openapi.json`) вимкнено;
- адреса відвідувача для ліміту спроб входу — із заголовків проксі (`True-Client-IP`, `X-Forwarded-For`), плюс запасний загальний ліміт 120 спроб за хвилину;
- пароль адмінки — щонайменше 16 символів;
- бот працює через webhook у тому ж процесі.

## Команда запуску

```sh
alembic upgrade head && exec uvicorn api.render_app:app --host 0.0.0.0 --port ${PORT:-10000} --proxy-headers --forwarded-allow-ips='*' --no-server-header
```

- `alembic upgrade head` — база отримує нові міграції автоматично при кожному деплої;
- `--host 0.0.0.0 --port $PORT` — інакше Render не бачить сервер і деплой падає;
- `--proxy-headers` — Render приймає HTTPS і передає запит далі по HTTP; FastAPI має знати, що для браузера це `https`.

## Health endpoint

| Адреса | Що перевіряє | Хто звертається |
|---|---|---|
| `GET /api/ping` | лише «сервер працює», **без бази** | Render (Health Check Path, кожні 5 с) і будильник cron-job.org |
| `GET /api/health`, `GET /healthz` | сервер **і** підключення до Neon | людина вручну, smoke test |

Усі три → `{"status": "ok"}`, приймають і `HEAD` (`curl -I`), працюють без входу й на будь-якій адресі, без перенаправлення на домен. Після кожного деплою Render чекає `200` від Health Check Path — до того новий деплой не стане Live, і старий працює далі; базу новий сервер перевіряє ще під час старту (`check_db`), тож без неї деплой не запуститься.

Чому Health Check Path — не `/api/health`: Render звертається до нього постійно, і кожна перевірка будила б базу Neon — вона не засинала б і витрачала безкоштовний ліміт годин ([DEBUG.md](../DEBUG.md), розділ 27).

## Бот на Render

При старті сайт реєструє в Telegram адресу `https://car-finance-dccw.onrender.com/api/telegram/webhook` із секретом. Секрет обчислюється з `BOT_TOKEN` (нової змінної не треба); запит без нього → `403`. Сайт відповідає Telegram одразу, а повідомлення обробляє у фоні — інакше під час довгої відповіді AI Telegram надіслав би його вдруге.

Перевірити й керувати з ПК:

```sh
docker compose run --rm bot python -m app.telegram_webhook status   # куди Telegram надсилає повідомлення
docker compose run --rm bot python -m app.telegram_webhook off      # повернути бота на ПК
```

Бот на ПК, поки webhook увімкнено, **не запускається** і пише в лог чому: polling із тим самим токеном конфліктує з webhook. Щоб тимчасово повернути бота на ПК — `off`, потім `docker compose restart bot`. Наступний деплой або перезапуск Render знову увімкне webhook.

## Як оновлювати

```
нова гілка → зміни → git diff → preflight → commit → push → PR → CI ✅ → merge у main → CI на main ✅ → Render збирає й деплоїть сам
```

- **Preflight** на ПК: `docker compose run --rm preflight`; той самий скрипт — у **GitHub Actions** на кожен PR.
- **Auto-Deploy: After CI Checks Pass** (Render → Settings → Deploy): Render деплоїть `main` лише після зеленого CI; ❌ — деплою немає.
- `main` захищений: лише через PR із ✅ `preflight`.

Повний процес, чеклісти до й після merge, revert і rollback — [maintenance.md](maintenance.md).

Render бачить лише закомічене й відправлене в GitHub. Який commit працює — у Render → **Events** (`Deploy live for <hash>`); звірити з `git log --oneline -1` на `main`.

Якщо новий деплой зламав сайт: Render → **Events** → попередній успішний деплой → **Rollback** — і обов'язково `git revert` у `main`, інакше наступний деплой поверне поганий код ([maintenance.md](maintenance.md#якщо-production-зламався)).

Робочий цикл, коли щось не так:

```
помилка → Logs → гіпотеза → виправлення → перевірка локально → git diff → commit → PR → merge → новий деплой
```

### Перевірити образ локально, перед Render

```sh
docker build -f Dockerfile.render -t car-finance-render .
docker run --rm -p 127.0.0.1:10000:10000 --env-file .env -e PORT=10000 car-finance-render
```

Відкрити http://localhost:10000. Локально немає HTTPS-адреси, тому бот у цьому контейнері не вмикається (у лозі — «Немає HTTPS-адреси сайту… бот не працює»), а вхід через Telegram підтверджує бот на ПК. Увага: `docker run --env-file` не знімає лапки зі значень `.env`.

## Production smoke test

Статус **Live** ще не означає, що все працює. Перевірено після першого деплою:

| Перевірка | Результат |
|---|---|
| `https://car-finance-dccw.onrender.com` — сторінка сайту | ✅ |
| `http://` → `https://` | ✅ 301 |
| заголовки безпеки (HSTS, X-Frame-Options та ін.) | ✅ |
| `GET /api/health` (з перевіркою Neon); пізніше додано `GET /api/ping` (без бази) | ✅ 200 |
| `/docs` вимкнено | ✅ |
| без входу `/api/summary` | ✅ 401 |
| підроблений запит на webhook | ✅ 403 |
| вхід за паролем, cookie `Secure` | ✅ |
| `GET /api/summary`, `GET /api/transactions` | ✅ 200 |
| `POST /api/transactions` → запис у Neon → видно в таблиці → видалено | ✅ |
| вхід через Telegram у браузері | ✅ (вручну) |
| бот: `/start`, «Мої авто» | ✅ (вручну) |
| додавання операції — таблиця й баланс оновились | ✅ (вручну) |
| AI-чат | ✅ (вручну) |
| Telegram: webhook на адресу Render, черга повідомлень порожня (`telegram_webhook status`) | ✅ |
| Neon після тесту: версія схеми `0008`, тестових даних немає | ✅ |

Тестові дані після перевірки видалені.

## Типові помилки

| Симптом | Причина | Що зробити |
|---|---|---|
| Build: `failed to read dockerfile` | у Render вказано не той файл | Dockerfile Path = `./Dockerfile.render` |
| Build: помилка на `npm ci` | `package-lock.json` не збігається з `package.json` | локально `npm install` у `frontend`, закомітити lock-файл |
| Образ зібрався, але процес завершився | неправильна команда, модуль, змінна або порт | Logs: `Не задано DATABASE_URL` — додати змінну; сервер має слухати `0.0.0.0:$PORT` |
| `Port scan timeout` / `No open ports detected` | сервер слухає `127.0.0.1` або інший порт | `--host 0.0.0.0 --port $PORT` (уже в `Dockerfile.render`) |
| Health check не проходить | сервер не стартував: у Logs — помилка старту, часто `check_db` не може підключитися до Neon | перевірити `DATABASE_URL` у Environment і Logs; Health Check Path — `/api/ping` |
| Neon → Branches завжди **Active**, CU-години ростуть без відвідувачів | щось постійно смикає адресу з базою (`/api/health`) або тримає з'єднання | Health Check Path і будильник — `/api/ping`; у Logs не має бути частих «Підключено до бази» ([DEBUG.md](../DEBUG.md), розділ 27) |
| Сайт: «Вхід на сайт закрито… закороткий» (`503`) | `ADMIN_PASSWORD` коротший за 16 символів | новий довгий пароль у Render і в `.env` |
| Вхід паролем працює на Render, а на ПК — ні (або навпаки) | у паролі є `$`: Docker Compose підставляє замість `$...` іншу змінну, і на ПК пароль коротшає | у `.env`: `ADMIN_PASSWORD='...'` (одинарні лапки). Або пароль без `$` |
| Бот мовчить | webhook не зареєстровано або сервіс «прокидається» | `python -m app.telegram_webhook status`; у Logs — «Бот працює через webhook»; першої відповіді після сну чекати до хвилини |
| У Logs: «Немає HTTPS-адреси сайту» | немає `RENDER_EXTERNAL_URL` (локальний запуск образу) | на Render задається сам; вручну — `PUBLIC_URL=https://...` |
| Бот на ПК не стартує: «Бот уже працює на сервері через webhook» | так і задумано — бот живе на Render | нічого; або `telegram_webhook off`, щоб тимчасово повернути на ПК |
| Після деплою сайт виглядає по-старому | браузер тримає стару сторінку | Ctrl+Shift+R; `index.html` віддається з `no-cache`, тож зазвичай не потрібно |
| `429 Забагато спроб входу` | ліміт спроб (10 з адреси, 120 загалом за хвилину) | зачекати хвилину |
| Після merge Render не деплоїть | Auto-Deploy «After CI Checks Pass»: CI на `main` ще йде або червоний | GitHub → Actions: дочекатися ✅ або виправити ❌ через новий PR |
| Фото моделей авто є на ПК, а на Render — ні | Вікіпедія відхиляє запит із сервера (у Logs: «Вікіпедія недоступна … — повтор через 10 хв») | почекати 10 хв і оновити сторінку; запит має `User-Agent` з адресою сайту — див. [DEBUG.md](../DEBUG.md), розділ 24 |

## Обмеження безкоштовного Render

- **Сон:** без запитів 15 хвилин сервіс зупиняється; перший запит після цього (сайт або повідомлення боту) чекає запуску — до хвилини. **Удень цього немає:** будильник cron-job.org з 07:00 до 22:50 кожні 10 хв звертається до `/api/ping`; уночі сервіс спить, як раніше — [maintenance.md](maintenance.md#будильник-сервер-не-спить-база-спить).
- **Ресурси:** 512 MB пам'яті й частка процесора; локально образ займав ~313 MB — запас є, але небагато. Якщо пам'яті забракне, у Logs буде `Out of memory`, і Render перезапустить сервіс.
- **Години:** 750 безкоштовних годин роботи на місяць. З будильником удень — ~500 год; цілодобово було б ~730 — впритул, тому вночі сервіс спить.
- **Диск не зберігається:** після кожного деплою чи перезапуску файли в контейнері зникають. У нас усе — і фото авто — у Neon, тож це не заважає. Пам'ять AI-чату й незавершені діалоги бота (в оперативній пам'яті) після сну скидаються.
- **Pre-Deploy Command** недоступна — міграції запускаються в команді старту.
- Власний домен — і на безкоштовному тарифі, до 2 доменів: у нас `car-finance.pp.ua` і `www` ([domain.md](domain.md)).

## Безпека

- секрети — лише в Render Environment і в `.env` на ПК; в образ і Git не потрапляють (`.dockerignore`, detect-secrets перед кожним комітом);
- HTTPS від Render, `http://` перенаправляється; cookie — `Secure`, `HttpOnly`, `SameSite=Strict`;
- `ADMIN_PASSWORD` на сервері — щонайменше 16 символів: будь-який користувач бота отримує підписану сесію і міг би перебирати короткий пароль на своєму комп'ютері, щоб підробити сесію адміністратора;
- webhook — із секретним заголовком; без нього `403`;
- `/docs` вимкнено; заголовки `X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`, `Strict-Transport-Security`;
- ліміт спроб входу: 10 з однієї адреси й 120 загалом за хвилину. Адресу за проксі Render відвідувач може підробити, тому ліміт з адреси — лише гальмо; від засмічення бази захищає загальний ліміт.

Детальніше — [security.md](security.md).
