# AGENTS.md — правила роботи з цим репозиторієм для AI-агентів

Prompt каже, **що** зробити зараз. Цей файл — **як** правильно працювати з цим проєктом.
Прочитай його перед будь-якою зміною. Мова спілкування, коментарів і документації — українська.

## Продукт

**Car Finance** — облік фінансів пригону авто з-за кордону, ремонту й продажу:
Telegram-бот + web-адмінка, AI-аналіз витрат, AI-чат і дії AI з підтвердженням.
Працює в інтернеті: https://car-finance.pp.ua (Render).

```
React (frontend/) → FastAPI (api/) → спільна логіка (app/) → SQLAlchemy → Neon PostgreSQL
Telegram → бот (app/main.py) → та сама логіка app/
AI: Gemini (app/ai.py, app/chat.py, app/ai_actions.py)
```

## Структура

| Папка / файл | Що там |
|---|---|
| `api/` | backend FastAPI: `main.py` — усі `/api/...`, `auth.py` — вхід і сесії, `render_app.py` — сайт на Render (API + зібраний React), `car_images.py` — фото з Вікіпедії |
| `app/` | бот (aiogram) і спільна логіка для бота й сайту: `rules.py` — перевірка даних, `services.py` — облік, `models.py` — таблиці, `db.py`, `nbu.py` — курс НБУ, `photos.py`, AI-модулі, `telegram_webhook.py` |
| `migrations/` | міграції Alembic — **єдиний** спосіб змінювати структуру бази |
| `frontend/` | web-адмінка: React 18 + Vite; `public/` — іконки сайту |
| `tests/` | автотести `unittest` — без бази, мережі й секретів |
| `scripts/preflight.py` | усі перевірки перед commit/push (ті самі — у CI) |
| `.github/workflows/preflight.yml` | CI: GitHub Actions запускає preflight на кожен PR у main |
| `tools/` | плагін detect-secrets для токенів Telegram |
| `docs/` | документація: архітектура, база, безпека, деплой, домен, супровід, презентація, ідеї |
| `DEBUG.md` | розбір помилок, які вже траплялись, і як їх виправили |

Правила обліку й перевірки даних — лише в `app/rules.py` і `app/services.py`: бот і сайт мають
поводитися однаково. Не дублюй перевірки в `api/` чи в React.

## Запуск локально (Windows + Docker Desktop)

На ПК немає Python і Node — усе працює в Docker:

```powershell
docker compose up -d          # migrate → bot, api (http://localhost:8000/docs), frontend (http://localhost:5173)
docker compose logs -f api    # логи (або bot, frontend, migrate)
docker compose down
```

- Образи збирати через `docker build` (а не `docker compose build` — у цій версії Compose він просить окремий дозвіл):
  `docker build -q -t vib-coding-api:latest -t vib-coding-bot:latest -t vib-coding-migrate:latest .`
- Бот у production працює через webhook на Render — локальний бот із тим самим токеном не стартує, так задумано.
- Тести окремо: `docker compose run --rm --no-deps -T -v "${PWD}:/bot" api python -m unittest discover -s tests -t .`

## Production (Render)

- Один Web Service з **`Dockerfile.render`**: Node 22 збирає React у `frontend/dist`, Python 3.12 запускає
  `alembic upgrade head && uvicorn api.render_app:app --host 0.0.0.0 --port ${PORT:-10000} --proxy-headers`.
- Сервер слухає `0.0.0.0`, порт — зі змінної `PORT`. Не змінюй це.
- Перевірка роботи: `GET /api/ping` → `200 {"status":"ok"}` **без бази** — це Render Health Check Path і адреса будильника cron-job.org (07:00–22:50, кожні 10 хв). `GET /api/health` і `/healthz` — те саме з перевіркою бази, лише вручну.
- База Neon має засинати: не додавай частих звернень до бази (моніторинг, health check), і сервер не тримає з'єднань (`NullPool` в `app/db.py`). Деталі — `docs/maintenance.md`, `DEBUG.md` розділ 27.
- `APP_ENV=production`: cookie `Secure`, без `/docs`, `ADMIN_PASSWORD` ≥ 16 символів, бот через webhook.
- `CANONICAL_HOST=car-finance.pp.ua`: інші адреси перенаправляються на домен; webhook і health — без перенаправлення.
- Деплой — автоматично з `main` після зеленого CI. `render.yaml` немає: Render налаштований у панелі.
- Деталі — `docs/deploy.md`, `docs/domain.md`.

## Секрети

- **Ніколи** не додавай у Git `.env` і значення `BOT_TOKEN`, `DATABASE_URL`, `ADMIN_PASSWORD`, `GEMINI_API_KEY`,
  `ADMIN_TELEGRAM_IDS`, інші ключі й токени. У репозиторії — лише `.env.example` з назвами змінних.
- **Не друкуй** значення секретів у відповідях, логах чи командах — лише «є / немає» і формат (довжина, префікс).
- Секрети в `.env` і в Render → Environment вписує власник проєкту сам.
- Не передавай production-секрети в GitHub Actions — перевіркам вони не потрібні.
- Код не пише секрети в лог (рядок підключення до бази, токени, паролі).

## Приватні дані

Репозиторій публічний. У коді, документації й скриншотах — жодних імен людей, Telegram id і @username,
email, телефонів, номерів замовлень, VIN і даних власників авто. На скриншотах такі дані зафарбовувати.

## Git

- Кожна задача — в окремій гілці від свіжого `main`: `feature/...`, `fix/...`, `maintenance/...`.
  Ніколи не працюй напряму в `main`.
- **Commit і push — лише коли власник проєкту прямо скаже** («роби коміт», «так»).
  Pull Request створює і зливає власник.
- **Гілки не видаляти** — ні локально, ні на GitHub: це історія навчання.
- Без `git reset --hard` і `git push --force` для `main`. Повернути зміну — `git revert <commit>` (`docs/maintenance.md`).
- Маленькі коміти з описом українською; повідомлення — через файл: `git commit -F <файл>`.
- Структура бази змінюється лише новою міграцією Alembic; старі міграції не редагувати.

## Перевірки перед завершенням задачі

1. Показати `git diff` і коротко пояснити, які файли змінено і навіщо.
2. Запустити preflight:
   ```powershell
   docker compose run --rm preflight                 # повна перевірка, ~2–5 хв
   docker compose run --rm preflight --skip-docker   # швидко, без збирання образу Render
   ```
   Він перевіряє: файли для production, `.env` не в Git, значення з `.env` не скопійовані у файли Git,
   detect-secrets, компіляцію Python, автотести, production-збірку React, образ `Dockerfile.render`.
3. Повідомити результат: `PREFLIGHT PASSED` / `PREFLIGHT FAILED` і що саме не пройшло.
4. Перед комітом: `git status`, список staged-файлів, `git diff --cached --check`.
5. Нова логіка — з автотестом у `tests/` (без бази, мережі й секретів).

Якщо CI в PR червоний — прочитати лог failed step, знайти причину, зробити мінімальний fix. Не зливати з ❌.

## Документація

- Зміни поведінки, запуску чи деплою — оновити відповідні файли в `docs/`, `README.md`, а нові помилки — у `DEBUG.md`.
- `docs/presentation.md` оновлюється **разом** з документацією: дата «Оновлено» і таблиця «Як проєкт розвивався».
- Посилання на розділи (`#якір`) мають відповідати заголовкам.
