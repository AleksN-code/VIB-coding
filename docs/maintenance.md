# Супровід проєкту: безпечні зміни після запуску

Сайт уже працює в інтернеті (https://car-finance.pp.ua). Тепер кожна зміна має пройти автоматичні
перевірки, перш ніж потрапить у production. AI допомагає швидко писати код, а перевірки не дають
випадково зламати те, що вже працює.

```
задача → гілка feature/... fix/... maintenance/... → AI читає AGENTS.md → маленькі зміни → git diff
  → preflight (на ПК) → commit → push → Pull Request → CI (GitHub Actions)
      ❌ → лог → маленький fix → commit → push → CI знову
      ✅ → merge у main → CI на main → Render деплоїть → smoke test → production OK
                                                     (зламалось → revert / rollback)
```

| Інструмент | Роль | Де |
|---|---|---|
| **AGENTS.md** | пояснює AI правила проєкту: структура, запуск, production, секрети, Git, перевірки | [AGENTS.md](../AGENTS.md) (+ [CLAUDE.md](../CLAUDE.md) підключає його для Claude Code) |
| **Preflight** | ловить проблеми на ПК — до push | [scripts/preflight.py](../scripts/preflight.py) |
| **Автотести** | перевіряють логіку без бази й секретів | [tests/](../tests/) |
| **CI** | той самий preflight у чистому середовищі GitHub на кожен PR | [.github/workflows/preflight.yml](../.github/workflows/preflight.yml) |
| **Захист main** | з ❌ злити PR неможливо | GitHub → Settings → Rules |
| **Render** | деплоїть `main` лише після ✅ CI | Render → Settings → Deploy → Auto-Deploy |
| **Smoke test** | перевіряє справжній сайт після деплою | [нижче](#чекліст-після-merge-smoke-test) |
| **Revert / Rollback** | швидко повертає робочу версію | [нижче](#якщо-production-зламався) |

## AGENTS.md

Prompt каже, **що** зробити зараз; AGENTS.md — **як** правильно працювати з цим репозиторієм. Один раз
описано: де backend (`api/`), бот і спільна логіка (`app/`), React (`frontend/`), міграції; як запускати в Docker;
що production — `Dockerfile.render`, `0.0.0.0:$PORT`, `/api/health`; які секрети не можна комітити й друкувати;
правила Git (гілка на задачу, коміт лише за командою власника, гілки не видаляти); що перевірити перед
завершенням задачі.

AGENTS.md — відкритий формат, його читають різні AI-агенти (Cursor, Codex, Copilot та ін.). Claude Code шукає
`CLAUDE.md` — тому там один рядок `@AGENTS.md`: правила лежать в одному місці й не розходяться.

Репозиторій публічний — в AGENTS.md немає приватних даних.

## Preflight

Одна команда відповідає на питання: «Чи готовий цей код взагалі залишити мій комп'ютер?»

```powershell
docker compose run --rm preflight                 # повна перевірка
docker compose run --rm preflight --skip-docker   # швидше: без збирання образу Render
```

На ПК немає Python і Node, тому preflight працює в контейнері ([scripts/preflight.Dockerfile](../scripts/preflight.Dockerfile)):
Python 3.12 і Node 22 — як на Render, Docker CLI — щоб зібрати образ через Docker Desktop.
У GitHub Actions той самий скрипт запускається напряму: `python scripts/preflight.py`. Одна логіка — і на ПК, і в CI.

| # | Перевірка | Що ловить |
|---|---|---|
| 1 | Файли для production | немає `Dockerfile.render`, `.env.example`, lock-файлу; у `Dockerfile.render` зник `0.0.0.0`, `$PORT`, міграції чи збірка React |
| 2 | `.env` не в Git | `.env` (чи `.env.local` тощо) потрапив у Git; `.env` немає в `.gitignore` |
| 3 | Значення з `.env` не в файлах Git | секрет скопійовано в код чи документацію (лише на ПК: у CI `.env` немає — «пропущено») |
| 4 | detect-secrets | схожі на ключі й токени рядки, яких немає в `.secrets.baseline` |
| 5 | Python компілюється | синтаксичні помилки (`compileall`) |
| 6 | Автотести | зламана логіка (`python -m unittest discover -s tests -t .`) |
| 7 | Production-збірка React | `npm ci` + `npm run build` — те, що працює в `npm run dev`, ще не обов'язково збирається |
| 8 | Образ `Dockerfile.render` | той самий образ, що збирає Render |

Перевірки йдуть до кінця, навіть якщо одна впала, — видно всі проблеми одразу. Значення секретів скрипт
не друкує — лише назви змінних і файлів. Робочі `frontend/node_modules` і `dist` не чіпає (збирає в тимчасовій
копії), `__pycache__` у проєкті не створює.

```
============================================================
  OK         Файли для production
  OK         .env не в Git
  OK         Значення з .env не в файлах Git
  OK         Сканер секретів (detect-secrets)
  OK         Python компілюється
  OK         Автотести (tests/)
  OK         Production-збірка React
  OK         Образ Dockerfile.render
  час: 37 с

PREFLIGHT PASSED
```

`PREFLIGHT FAILED` — код не пушимо. Перший запуск довший (збирається образ preflight і шари Render).
Після зміни `requirements.txt` перезібрати образ preflight:

```powershell
docker build -f scripts/preflight.Dockerfile -t vib-coding-preflight:latest .
```

## Автотести

`tests/` — 42 тести на стандартному `unittest`, без нових бібліотек. Працюють **без бази, інтернету й секретів** —
однаково на ПК і в GitHub (справжню базу Neon у CI не даємо: тоді GitHub знав би її пароль).

| Файл | Що перевіряє |
|---|---|
| `test_rules.py` | правила даних: сума, VIN, рік, дата (не в майбутньому), валюта, опис, пробіг |
| `test_auth.py` | сесії: підпис, підробка, строк дії, ролі, новий пароль скасовує сесії, довжина пароля (16 на сервері), ліміт спроб |
| `test_money_and_photos.py` | перерахунок грн ↔ $; AI не може вигадати суму чи валюту; фото стискається, геолокація зникає |
| `test_car_images.py` | фото з Вікіпедії: `User-Agent` з контактом, кеш, повтор через 10 хв після помилки (мережа підмінена) |
| `test_site.py` | сайт, як на Render: сторінки React, іконки, заголовки безпеки, 401 без входу, `/healthz` на будь-якій адресі, перенаправлення на домен |

Окремо, без решти preflight:

```powershell
docker compose run --rm --no-deps -T -v "${PWD}:/bot" api python -m unittest discover -s tests -t .
```

Нова логіка — з тестом поруч. Те, що тести не покривають (база, Gemini, Telegram), перевіряє smoke test.

## CI: GitHub Actions

[.github/workflows/preflight.yml](../.github/workflows/preflight.yml) — на кожен Pull Request у `main` і на кожен push у `main`:

```
GitHub отримує код → чиста Ubuntu → Python 3.12, Node 22 → pip install → python scripts/preflight.py → ✅ / ❌
```

- CI **лише перевіряє** код — це не деплой;
- секретів CI не отримує: вони не потрібні, production-секрети живуть лише в Render → Environment;
- права — лише читати код (`permissions: contents: read`);
- новий push у ту саму гілку скасовує попередню, вже непотрібну перевірку;
- для публічного репозиторію GitHub Actions безкоштовні; одна перевірка — близько хвилини.

### Якщо CI FAILED

Червоний CI — нормально: він для цього і є. Неправильно — зливати з ❌.

```
PR → Checks (або Details біля ❌) → failed job → failed step → лог → причина
   → маленький fix → preflight → commit → push → CI запускається сам
```

AI для виправлення краще дати конкретний лог: «Ось помилка GitHub Actions. Визнач причину. Не змінюй нічого
зайвого. Зроби мінімальний fix.»

Перший CI у проєкті був червоним: сканер секретів шукав наш плагін за шляхом `/code/...`, який є лише в
Docker-контейнері на ПК. Виправлення — один рядок, див. [DEBUG.md](../DEBUG.md), розділ 26.

## Захист main

GitHub → **Settings → Rules → Rulesets** → `main protection` (Active, Bypass list порожній — обійти не може ніхто):

| Правило | Навіщо |
|---|---|
| **Restrict deletions** | `main` не можна видалити |
| **Block force pushes** | історію `main` не можна переписати (`push --force`) |
| **Require a pull request before merging**, approvals: **0** | у `main` — лише через PR; 0 — бо в проєкті один розробник і власний PR інакше не злити |
| **Require status checks to pass**: `preflight` | з ❌ кнопка Merge заблокована |

Тому й повернення зміни — теж через PR (див. нижче), напряму `git push origin main` не пройде.

## Render: деплой лише після зеленого CI

Render → сервіс → **Settings → Deploy → Auto-Deploy: After CI Checks Pass**.

```
merge → main → CI на main → ✅ → Render деплоїть
                         → ❌ → деплою немає, production лишається на попередній версії
```

Render чекає, поки завершаться перевірки нового коміту, тож деплой починається на 1–2 хвилини пізніше.
Без жодної перевірки Render теж не деплоїть — у нас CI запускається на кожен push у `main`, тому перевірка є завжди.

## Чекліст перед merge

- [ ] робота не в `main`, а в окремій гілці;
- [ ] AI прочитав AGENTS.md;
- [ ] `git diff` переглянуто, зрозуміло, що й навіщо змінено;
- [ ] `.env` не в Git, секрети не закомічені (preflight, кроки 2–4);
- [ ] Python компілюється, тести проходять, React і `Dockerfile.render` збираються (preflight, кроки 5–8);
- [ ] `PREFLIGHT PASSED`;
- [ ] Pull Request створено;
- [ ] GitHub Actions: ✅ `preflight`.

Тільки тоді — **Merge**.

## Чекліст після merge (smoke test)

Зелений CI не гарантує, що production працює: тести не ходять у справжню базу, Gemini й Telegram.

- [ ] GitHub → Actions: CI для `main` ✅;
- [ ] Render → Events: `Deploy live for <hash>` — той самий commit, що `git log --oneline -1` на `main`;
- [ ] домен відкривається, HTTPS працює, перевірка роботи — `200`:
  ```powershell
  curl.exe -sI https://car-finance.pp.ua              # HTTP/1.1 200
  curl.exe -s https://car-finance.pp.ua/healthz       # {"status":"ok"} — разом з перевіркою Neon
  curl.exe -sI http://car-finance.pp.ua               # 301 → https://car-finance.pp.ua/
  ```
- [ ] React-сторінка завантажується, вхід працює, видно авто й операції (API + Neon);
- [ ] основний сценарій: додати тестову операцію → видно в списку → видалити;
- [ ] якщо змінювали AI — один тестовий запит AI-аналізу або AI-чату;
- [ ] бот відповідає на `/start`;
- [ ] Render → Logs: немає постійних `500`, traceback чи перезапусків.

## Якщо production зламався

preflight ✅, CI ✅, Render «Deploy live» — а на сайті проблема. Не робимо хаотичних змін:

1. `/healthz` — відповідає? (`503` — проблема з базою, немає відповіді — сервіс не стартував);
2. Render → **Logs** — що саме падає;
3. Render → **Events** і `git log --oneline` — після якого commit з'явилось;
4. рішення: **маленький fix** (якщо причина зрозуміла) або **швидко повернути попередню версію**.

### Git revert — повернути зміну в коді

Історію `main` не переписуємо (`git reset --hard`, `git push --force` — ні; захист main їх і не пропустить).
`git revert` створює **новий** commit, який скасовує поганий, — історія лишається зрозумілою:

```powershell
git switch main
git pull
git log --oneline                        # знайти поганий commit
git switch -c fix/revert-<hash>
git revert <hash>                        # для merge-коміту PR: git revert -m 1 <hash>
docker compose run --rm preflight
git push -u origin fix/revert-<hash>     # → PR → CI ✅ → merge → Render деплоїть
```

Простіше: на сторінці злитого PR у GitHub є кнопка **Revert** — вона сама створює такий PR.

### Render rollback — найшвидше

Render → **Events** → попередній успішний деплой → **Rollback**. Сайт повертається за хвилину, але:

```
Render rollback ≠ виправлення репозиторію
```

У `main` лишився поганий код — наступний деплой поверне його. Тому після аварійного rollback — обов'язково
`git revert` (або fix) у `main`.

### База даних — окремо від коду

Відкат коду **не** повертає базу назад у часі. Якщо нова версія вже змінила структуру Neon (міграція)
чи записала нові дані — старий образ працюватиме з новою базою.

- Наші міграції запускаються при старті (`alembic upgrade head` у `Dockerfile.render`). Старий код зазвичай
  працює з новими колонками чи таблицями (він їх просто не бачить), але **не** з видаленими чи перейменованими.
- Тому зміни бази — «спершу додати»: нова колонка/таблиця в одному PR, видалення старої — пізніше, окремо.
- `alembic downgrade` — лише свідомо: дані з видалених колонок не повернуться.
- Перед ризикованою міграцією — резервна гілка (branch) бази в Neon; Neon також вміє відновити базу на момент
  у минулому в межах вікна історії (на безкоштовному тарифі воно коротке).

## Обмеження

- Тести не торкаються бази, Gemini й Telegram — це перевіряє smoke test після деплою.
- Preflight на ПК потребує запущеного Docker Desktop.
- CI додає 1–2 хвилини до кожного PR і до деплою.
- Захист main стосується всіх, і власника теж: навіть документацію — лише через PR із ✅.
