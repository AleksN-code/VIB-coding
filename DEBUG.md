# DEBUG

Помилки, які траплялися під час роботи над Telegram-ботом, і як їх виправили.

## 1. Docker не запущений

**Коли:** під час збирання образу бота командою `docker compose build` / `docker compose up --build`.

**Повідомлення:**

```
failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine;
check if the path is correct and if the daemon is running:
open //./pipe/dockerDesktopLinuxEngine: The system cannot find the file specified.
```

**Причина:** Docker встановлений, але Docker Desktop не був запущений. Команда `docker` є, а Docker Engine, до якого вона звертається, — ні. Docker Desktop не стартує сам після перезавантаження ПК, якщо це не налаштовано.

**Виправлення:** запустити Docker Desktop через меню «Пуск» і дочекатися, поки він повністю завантажиться.

**Перевірка:**

```powershell
docker info --format "{{.ServerVersion}}"
```

Команда має вивести версію (наприклад, `29.9.2`), а не помилку.

## 2. Тунель ngrok не запускався без authtoken

**Коли:** під час спроби відкрити nginx в інтернет командою `ngrok http 8080`.

**Повідомлення** (від `ngrok config check`):

```
ERROR:  GetFileAttributesEx C:\Users\<user>\AppData\Local\ngrok\ngrok.yml:
The system cannot find the path specified.
```

**Причина:** ngrok був встановлений, але не налаштований: файлу конфігурації з токеном акаунта ще не існувало. Без authtoken ngrok v3 не відкриває тунелі.

**Виправлення:** взяти authtoken на https://dashboard.ngrok.com/get-started/your-authtoken і виконати:

```powershell
ngrok config add-authtoken <ВАШ_ТОКЕН>
```

Токен — секрет: його вводять самостійно в терміналі, не вставляють у чат, код або репозиторій.

**Перевірка:**

```powershell
ngrok config check
```

Має вивести `Valid configuration file at ...`.

## 3. `KeyboardInterrupt` у логах бота після збереження файлу

**Коли:** у режимі розробки з automatic restart (watchfiles у `docker-compose.yml`), коли `app/main.py` було збережено двічі з інтервалом приблизно в секунду.

**Повідомлення** (`docker compose logs bot`):

```
[08:40:00] 1 change detected
...
[08:40:01] 1 change detected
Traceback (most recent call last):
  ...
  File "/bot/app/main.py", line 3, in <module>
    import asyncio
  ...
KeyboardInterrupt
INFO:aiogram.dispatcher:Start polling
```

**Причина:** watchfiles на кожну зміну зупиняє бота і запускає його знову. Друга зміна прийшла, коли бот ще стартував після першої, тому watcher перервав цей запуск сигналом — Python показав це як `KeyboardInterrupt`. Помилки в коді немає.

**Виправлення:** нічого виправляти не потрібно — одразу після цього бот запускається нормально. Щоб такого не було, достатньо зберігати файл один раз. Те саме буває при перемиканні гілок Git, коли файли в `app/` змінюються кілька разів поспіль.

**Варіант тієї самої ситуації:** якщо запуск перервано саме під час завантаження бібліотеки pydantic (її використовує aiogram), замість `KeyboardInterrupt` в останньому рядку буде:

```
  KeyboardInterrupt:
pyo3_runtime.PanicException: Error building schema validator:
  KeyboardInterrupt:
```

Причина та сама — перед цим у логах кілька `1 change detected` поспіль, а після — нормальний `Start polling`.

**Перевірка:** останні рядки логів мають бути без помилок:

```
INFO | aiogram.dispatcher | Start polling
INFO | aiogram.dispatcher | Run polling for bot @<ваш_бот>
```

Якщо ж traceback закінчується не `KeyboardInterrupt`, а, наприклад, `SyntaxError` або `NameError`, і після нього немає `Start polling` — це справжня помилка в коді, її треба виправити в `app/main.py`.

## 4. Неправильний токен бота (`TelegramUnauthorizedError`)

**Коли:** змодельовано навмисно — у `.env` справжній токен замінили на вигаданий у правильному форматі й перестворили контейнер:

```
BOT_TOKEN=123456789:AAwrong-token-for-debug-test-1234567
```

```powershell
docker compose up -d --force-recreate
```

**Повідомлення** (`docker compose logs bot`):

```
INFO | __main__ | Бот запускається
INFO | aiogram.dispatcher | Start polling
INFO | aiogram.dispatcher | Polling stopped
Traceback (most recent call last):
  ...
  File "/bot/app/main.py", line 50, in main
    await dp.start_polling(bot)
  ...
    user: User = await bot.me()
  ...
aiogram.exceptions.TelegramUnauthorizedError: Telegram server says - Unauthorized
```

**Причина:** формат токена правильний (`<цифри>:<символи>`), тому бот починає запуск. Але перед отриманням повідомлень aiogram запитує в Telegram дані бота (метод `getMe`), і Telegram відповідає `Unauthorized` — бота з таким токеном не існує. Так само буде, якщо токен скопійовано з помилкою або його відкликали в @BotFather (`/revoke`).

**На що звернути увагу:** контейнер при цьому залишається в стані `running` (`docker compose ps`), бо watchfiles продовжує працювати й чекає на зміни коду. Тобто за статусом контейнера проблему не видно — тільки за логами: є `Polling stopped` і traceback, а рядка `Run polling for bot @...` немає. Бот на повідомлення не відповідає.

Якщо токен має неправильний формат (наприклад, `BOT_TOKEN=abc`), помилка буде інша — `TokenValidationError: Token is invalid!`: aiogram відхиляє такий токен ще до звернення до Telegram.

**Виправлення:**

1. Перевірити токен у @BotFather (`/mybots` → бот → **API Token**) і вставити його в `.env` повністю, без пробілів і лапок.
2. Перестворити контейнер — `docker compose restart` і watcher не підхоплюють змін у `.env`, бо змінні середовища читаються лише при створенні контейнера:

   ```powershell
   docker compose up -d --force-recreate
   ```

**Перевірка:** у логах має з'явитися рядок з іменем бота:

```
INFO | aiogram.dispatcher | Run polling for bot @<ваш_бот>
```

## 5. Авто не додається: бот мовчить (`Update ... is not handled`)

**Коли:** перша версія команди `/addcar`. Користувач натиснув `/addcar` у списку команд, отримав підказку з форматом і надіслав дані авто (`BMW X5 2018`) окремим повідомленням.

**Що бачив користувач:** бот відповів підказкою на `/addcar`, а на `BMW X5 2018` — нічого. Авто в базі не з'явилося.

**Повідомлення** (`docker compose logs bot`) — помилок немає, але частина оновлень не оброблена:

```
INFO | aiogram.event | Update id=836014079 is handled. Duration 80 ms ...
INFO | aiogram.event | Update id=836014080 is not handled. Duration 0 ms ...
```

Перевірка в базі через `psql`: `users` — 1, `cars` — 0.

**Причина:** помилка в дизайні бота, а не в даних користувача.

- Перша версія розуміла дані авто лише в тому самому повідомленні, що й команда: `/addcar BMW X5 2018`.
- Коли команду натискають у списку, Telegram надсилає `/addcar` **без даних**.
- Наступне повідомлення `BMW X5 2018` — звичайний текст. Жоден обробник на нього не був розрахований, тому aiogram пропустив його (`is not handled`), а бот нічого не відповів.

**Виправлення:**

1. Після `/addcar` без даних бот переходить у стан «чекаю дані авто» (FSM, `AddCarForm.entering_car`) і приймає наступне повідомлення як марку, модель і рік.
2. Якщо дані неправильні, бот пояснює помилку і лишається на цьому кроці.
3. Додано обробник «усе інше» (`unknown_message`): на будь-яке незрозуміле повідомлення бот відповідає «Не зрозумів повідомлення» і показує меню — бот більше ніколи не мовчить.
4. Додано кнопки меню («🚗 Додати авто» тощо), щоб не потрібно було пам'ятати формат команд.

**Перевірка:** «🚗 Додати авто» → `BMW X5 2018` → бот відповідає «✅ Авто додано», у логах:

```
INFO | __main__ | Додано авто car_id=... від user_id=...
```

**Висновок:** рядки `is not handled` у логах — ознака того, що користувач робить щось, чого бот не очікує. Їх варто перевіряти, навіть коли помилок немає.

## 6. Перехід на Alembic: таблиці вже існують

**Коли:** підключення міграцій Alembic до бази, яку раніше створив сам бот (`Base.metadata.create_all`). У базі вже були 4 таблиці й справжні дані — 5 витрат по BMW X6.

**Що сталося б без підготовки.** Перша міграція `0001_initial` створює таблиці. На базі, де вони вже є, `alembic upgrade head` упав би:

```
sqlalchemy.exc.ProgrammingError: (psycopg.errors.DuplicateTable) relation "categories" already exists
```

а сервіс `migrate` завершився б з `Exited (1)` — і бот з API не запустилися б (вони чекають на успішні міграції).

**Причина:** Alembic зберігає версію схеми в таблиці `alembic_version`. Її не було, тож Alembic вважав базу порожньою і почав би з першої міграції.

**Що зробили** (помилки так і не виникло):

1. Перевірили, що база **точно** відповідає `0001`: однакові таблиці, колонки, типи; `alembic_version` немає.
2. Позначили базу як таку, що вже має версію `0001`, нічого не виконуючи:

   ```powershell
   docker compose run --rm migrate alembic stamp 0001
   ```

3. Застосували лише нову міграцію: `docker compose run --rm migrate` → `Running upgrade 0001 -> 0002`.
4. Звірили результат через `psql` і `alembic check` → `No new upgrade operations detected`.

PostgreSQL виконує міграцію в одній транзакції: якби `0002` упала посередині, база лишилася б як до неї.

**Перевірка:**

```powershell
docker compose run --rm migrate alembic current    # 0002 (head)
```

**Висновок:** `stamp` потрібен один раз — для бази, створеної до Alembic. Нова порожня база (наприклад, на Render) отримує всю схему звичайним `alembic upgrade head`.

## 7. Адмінка: «Backend API не відповідає (HTTP 500)»

**Коли:** змодельовано навмисно — зупинили сервіс API, адмінка лишилася запущеною:

```powershell
docker compose stop api
```

**Що бачить користувач:** в адмінці замість даних — блок «Не вдалося отримати дані: Backend API не відповідає (HTTP 500)» зі списком, що перевірити, і кнопкою «Спробувати ще раз».

**Відповідь на запит** `http://localhost:5173/api/summary`:

```
HTTP 500, content-type: text/plain   (порожня відповідь)
```

**Причина:** браузер звертається не до API напряму, а до dev-сервера Vite (`localhost:5173/api/...`), який пересилає запит на `api:8000`. Коли API зупинений, пересилати нікуди — і вже Vite відповідає `500` не в JSON. `frontend/src/api.js` розпізнає саме цей випадок (помилка + не JSON) і показує зрозумілий текст замість технічної помилки.

**Виправлення:**

```powershell
docker compose ps              # api — не running?
docker compose up -d api       # запустити
docker compose logs api        # якщо не стартує — шукати причину тут
```

Потім в адмінці — «Спробувати ще раз».

**Перевірка:** http://localhost:8000/api/health → `{"status":"ok"}`, адмінка показує дані.

**Чим відрізняються помилки:**

| Що в адмінці | Де проблема |
|---|---|
| «Backend API не відповідає (HTTP 500)» | API не запущений або впав — `docker compose logs api` |
| «База даних тимчасово недоступна» | API працює, але не може дістатися до Neon — перевірити `DATABASE_URL` і доступ до інтернету |
| екран входу замість даних | API працює, але немає входу або сесія закінчилась (`401`) — увійти паролем адмінки |
| «Немає з'єднання з backend API» | не запущений сам `frontend` або немає мережі |

## 8. Номери записів «стрибають» (категорія з id 61)

**Коли:** після міграції `0002` нова категорія «Продаж авто» отримала номер **61**, а не 7. Так само номери користувачів і операцій починалися не з 1.

**Причина:** номери (`id`) видає лічильник PostgreSQL (sequence), і він **ніколи не повертає вже виданий номер** — навіть якщо запис не зберігся:

- стара версія бота під час кожного запуску намагалася додати 6 категорій (`INSERT … ON CONFLICT DO NOTHING`). Категорії вже були, запис не відбувався, але лічильник щоразу витрачав 6 номерів. За ~9 перезапусків — понад 50 номерів;
- тести в транзакціях, які потім скасовували, теж витрачали номери.

**Чи це проблема:** ні. `id` — лише унікальний ідентифікатор, а не порядковий номер; пропуски нормальні для будь-якої бази. Покладатися на «id без пропусків» не можна.

**Що змінилося:** категорії тепер створюють міграції — один раз, а не під час кожного запуску бота.

Те саме відбувається з тестовими записами: перевірки керування даними створювали тестові авто й операції і видаляли їх, тому наступне справжнє авто отримує номер на кілька більший, ніж очікується.

## 9. Адмінка перестала відкриватися після перемикання гілки

**Коли:** після `git checkout main` / `git pull` адмінка на http://localhost:5173 не відкривалася, хоча контейнер `admin-frontend` працював.

**Що бачили:**

```
Invoke-WebRequest http://127.0.0.1:5173/
Базовое соединение закрыто: Соединение было неожиданно закрыто.
```

У логах `docker compose logs frontend`:

```
vite.config.js changed, restarting server...
server restarted.
  ➜  Local:   http://localhost:5173/
  ➜  Network: use --host to expose
```

**Причина:** Git перезаписав файли проєкту, зокрема `frontend/vite.config.js`. Vite стежить за своїм файлом налаштувань і перезапустився, але прочитав його в момент, коли файл ще дописувався, — і запустився з налаштуваннями за замовчуванням: слухати лише всередині контейнера (`localhost`), а не `0.0.0.0`. Docker пересилає порт 5173 у контейнер, але там на цьому адресі ніхто не слухав. Підказка — рядок `Network: use --host to expose` замість `Network: http://172.18.0.x:5173/`.

**Виправлення:**

```powershell
docker restart admin-frontend
```

**Щоб не повторювалося:** у `frontend/package.json` команда запуску тепер `vite --host 0.0.0.0` — адреса задана в самій команді, тож навіть невдале перечитування `vite.config.js` її не скидає.

**Перевірка:** у логах `Network: http://172.18.0.x:5173/`, сторінка відкривається.

## 10. Кнопки бота мовчать: `CallbackData` і порожнє значення

**Коли:** крок 6 — нові кнопки «Мої авто → Операції → операція» (переглянути, змінити, видалити). Під час перевірки симуляцією бот на натискання не відповідав **нічим** — ні повідомленням, ні помилкою в логах. У Telegram це виглядало б так: кнопка «крутиться» і нічого не відбувається.

**Як знайшли:** перевірили, як aiogram розбирає дані кнопки:

```python
>>> TxCb(action="show", tx_id=38).pack()
'tx:show:38:'
>>> TxCb.unpack("tx:show:38:")
pydantic_core.ValidationError: 1 validation error for TxCb
value
  Input should be a valid string [type=string_type, input_value=None, input_type=NoneType]
```

**Причина:** кнопка описана класом `CallbackData` з полем `value: str = ""`. Під час упаковки порожній рядок стає порожнім місцем у `tx:show:38:`, а під час розбору aiogram перетворює порожнє місце на `None`. Поле оголошене як «лише текст», тому розбір падає. Фільтр aiogram цю помилку тихо ковтає і вважає, що кнопка «не підійшла», — тому жоден обробник не викликався і в лог нічого не потрапило.

**Виправлення:** оголосити поле так, щоб `None` був дозволений:

```python
class TxCb(CallbackData, prefix="tx"):
    action: str
    tx_id: int
    value: str | None = None   # було: value: str = ""
```

**Щоб помилка не була мовчазною:** наприкінці `app/main.py` додано обробник для будь-якої кнопки, яку не впізнав жоден інший, — бот відповідає «Ця кнопка вже не діє. Відкрийте «📋 Мої авто» ще раз.». Так само відповідають кнопки зі старих повідомлень, формат яких змінився.

**Висновок:** перевіряти бота не лише «чи запускається», а й чи спрацьовує кожна кнопка. Для цього використовувалась симуляція: скрипт подає в `dispatcher` повідомлення й натискання кнопок, а відповіді бота перехоплює (у Telegram нічого не надсилається).

## 11. Gemini: модель зі шпаргалки недоступна (`404 NOT_FOUND`)

**Коли:** перший запит до Gemini з моделлю `gemini-2.5-flash`, як у прикладі уроку:

```powershell
docker compose run --rm api python -m app.check_llm
```

```
✓ GEMINI_API_KEY задано (довжина 53)
✓ доступні Flash-моделі: gemini-2.5-flash, gemini-2.5-flash-image, gemini-2.5-flash-lite, …
❌ Запит до gemini-2.5-flash не вдався: 404 NOT_FOUND — This model models/gemini-2.5-flash
   is no longer available to new users. Please update your code to use models/gemini-3.8-flash …
```

**Причина:** Google прибирає старі моделі для нових користувачів. Модель ще є в списку (`models.list`), але новий ключ уже не може її викликати. Ключ при цьому правильний — список моделей він отримав.

**Виправлення:** модель не зашита в код, а задається змінною `GEMINI_MODEL` (за замовчуванням `gemini-3.8-flash`). Список моделей, доступних саме вашому ключу, показує `app.check_llm`.

**Висновок:** назви моделей LLM швидко застарівають — тримати їх у налаштуваннях (`.env`), а не в коді, і мати окрему перевірку `check_llm`.

## 12. Gemini перевантажений (`503 UNAVAILABLE`, `504 DEADLINE_EXCEEDED`)

**Коли:** AI-аналіз в адмінці показав «Моделі Gemini зараз перевантажені або не відповідають». У логах API:

```
WARNING | app.ai | Gemini gemini-3.8-flash відповів помилкою 503 UNAVAILABLE
WARNING | app.ai | Gemini gemini-3.1-flash-lite відповів помилкою 503 UNAVAILABLE
...
WARNING | app.ai | Gemini gemini-3.8-flash відповів помилкою 504 DEADLINE_EXCEEDED
```

**Причина:** на безкоштовному тарифі сервери Gemini в пікові години відповідають «This model is currently experiencing high demand» (`503`) або не встигають за відведений час (`504` — Gemini отримує наш ліміт часу й сам повертає помилку, коли не вкладається). Основна модель `gemini-3.8-flash` того дня майже не відповідала. Перевантаження зазвичай коротке: повтор за кілька секунд часто проходить.

**Що зроблено:**

1. **Запасні моделі по черзі:** `gemini-3.8-flash` → `gemini-3.1-flash-lite` → `gemini-3.5-flash-lite` (`GEMINI_FALLBACK_MODELS` у `.env`).
2. **Повтор:** якщо не відповіла жодна — через 3 с ще один круг.
3. **Обмеження часу:** основній моделі 25 с, запасним 20 с, разом не довше хвилини. До цього аналіз усіх авто одного разу чекав 61,7 с, поки основна модель повернула `504`.
4. **Зрозумілі помилки:** «перевантажені й не відповіли навіть після повторної спроби» (`503`), «вичерпано ліміт» (`429`), «моделі не знайдено — перевірте назви в `.env`» (усі `404`, без даремного повтору).
5. **Якою моделлю зроблено аналіз** — видно під ним («модель gemini-3.1-flash-lite»).
6. **Порядок запасних — за швидкістю (08.12.2026).** Перевірка `check_llm` показала: `gemini-3.8-flash` знову `503`, `gemini-3.1-flash-lite` відповіла лише за 38,6 с (довше за її ліміт 20 с — тобто в аналізі це була б марна хвилина очікування), а `gemini-3.5-flash-lite` — за 2,3 с. Тому першою запасною тепер стоїть `gemini-3.5-flash-lite`: `gemini-3.8-flash` → `gemini-3.5-flash-lite` → `gemini-3.1-flash-lite`.
7. **Основна — lite-модель (08.12.2026).** `gemini-3.8-flash` за день жодного разу не відповіла швидко: `503` або 102–310 с. Кожен аналіз спершу чекав на неї (до 25 с) і лише потім ішов до запасної. Оскільки цифри рахує backend, а prompt v2 перевірено на `gemini-3.5-flash-lite` (`AI_PROMPT_NOTES.md`), основною стала вона: `gemini-3.5-flash-lite` → `gemini-3.1-flash-lite` → `gemini-3.8-flash`.

**Перевірка:** неіснуючі моделі (`GEMINI_MODEL=no-such-model-a`) — помилка про назви за 0,5 с; справжній аналіз після змін — 5,7 с (одне авто) і 11,5 с (усі авто).

**Висновок:** зовнішній AI-сервіс може не відповісти — продукт має це переживати: запасний варіант, повтор, обмеження часу й зрозуміле повідомлення замість «зависання».

## 13. `docker compose build`: «additional privileges requested»

**Коли:** урок 11 (AI-чат), після додавання LangGraph у `requirements.txt` потрібно було перезібрати образ:

```powershell
docker compose build api bot migrate
```

```
#1 [internal] load local bake definitions
additional privileges requested: pass "--allow=fs.read=Dockerfile" to grant requested privileges
```

**Причина:** нова версія Docker Compose (v5) збирає образи через `buildx bake`. Bake перевіряє, які файли поза своєю «зоною» читає збирання, і просить явного дозволу. Сама команда `docker compose build` такого параметра не має, а вимикати перевірку змінними середовища — означає вимикати захист.

**Виправлення:** зібрати образ звичайною командою `docker build` і дати йому ті назви, які чекає Compose (`<папка>-<сервіс>`):

```powershell
docker build -t vib-coding-api:latest -t vib-coding-bot:latest -t vib-coding-migrate:latest .
docker compose up -d api bot      # Compose бачить новий образ і перестворює контейнери
```

**Перевірка:** `docker compose logs api` — `Application startup complete.`; у контейнері є нові бібліотеки (`pip show langgraph`).

## 14. Конфлікт версій: `langchain-google-genai` і `google-genai`

**Коли:** підбір бібліотек для AI-чату — пробне встановлення (`pip install --dry-run`) найновіших версій разом з нашим `requirements.txt`:

```
ERROR: Cannot install google-genai==1.75.0 and langchain-google-genai==4.5.4
because these package versions have conflicting dependencies.
```

**Причина:** найновіший `langchain-google-genai` (4.5.4) вимагає `google-genai>=3.3.0`, 4.4.x — `>=2.20.0`, а наш AI-аналіз працює й перевірений на `google-genai 1.75.0`. Перехід на 3.x — це нова «мажорна» версія SDK, яку довелося б заново перевіряти в AI-аналізі.

**Виправлення:** узяти останню сумісну версію — `langchain-google-genai 4.3.7` (`google-genai>=1.65,<3`). Пробне встановлення підтвердило: `google-genai 1.75.0` і `pydantic 2.9.2` лишаються без змін:

```
langgraph==1.2.25
langchain-core==1.9.2
langchain-google-genai==4.3.7
```

**Висновок:** перед додаванням бібліотеки — `pip install --dry-run -r requirements.txt <нова>`: так видно конфлікти й що саме оновиться, ще до збирання образу.

## 15. Попередження `coroutine 'ClientResponse.json' was never awaited`

**Коли:** AI-чат, у моменти, коли Gemini відповідає помилкою (`503`, `504`). У лозі API чи бота:

```
WARNING | app.chat | AI-чат: Gemini gemini-3.5-flash-lite відповів помилкою 503
RuntimeWarning: coroutine 'ClientResponse.json' was never awaited
RuntimeWarning: Enable tracemalloc to get the object allocation traceback
```

**Причина:** на помилці моделі `langchain-core` збирає службові подробиці відповіді й викликає `response.json()`. Але `google-genai` ходить у мережу через `aiohttp` (він є в образі, бо потрібен aiogram), а там `json()` — асинхронна функція: її треба «чекати» (`await`), а LangChain цього не робить. Тому Python попереджає, що асинхронну функцію викликали й не дочекалися.

**Наслідки:** жодних. Самі помилки Gemini обробляються як завжди: наступна модель ланцюга, зрозуміле повідомлення користувачу. Ці подробиці потрібні лише для трасування LangSmith, а воно вимкнене.

**Рішення:** нічого не змінювати й не ховати попередження — це вада бібліотеки, а не нашого коду. Якщо в майбутніх версіях `langchain-core` її виправлять, попередження зникне саме.

## 16. AI-чат: модель «викликала» tool, коли tools уже вимкнено

**Коли:** перевірка ліміту звернень до tools (3 за одну відповідь). Щоб модель відповіла з тим, що вже має, її викликали без опису tools. Але в лозі після цього — знову виклик tool:

```
INFO | app.chat | AI-чат Gemini gemini-3.5-flash-lite: токени — запит 2246, відповідь 12, роздуми 0
INFO | app.chat_tools | AI-чат tool get_category_totals {} thread=… — ok за 242 мс
```

**Причина:** в історії розмови вже були виклики tools. Gemini «за зразком» з історії повернув ще один, хоч опису tools у запиті не було. LangGraph виконав його, бо так побудовано граф.

**Виправлення:** опис tools не прибирати, а передавати з режимом `tool_choice="none"` (у Gemini — `function_calling_config: NONE`): модель бачить tools, але викликати не може, лише відповісти (`app/chat.py`, `_llm`).

**Перевірка:** та сама розмова з вичерпаним лімітом — відповідь з пам'яті, `tools: —` у лозі.

**Висновок:** «не дати інструмент» і «заборонити його викликати» — різні речі. Обмеження краще задавати явно, засобами API моделі.

## 17. Git Bash: збірка frontend опинилась у папці `frontend/C:`

**Коли:** перевірка, що React-код збирається без помилок, у контейнері `frontend` з Git Bash:

```bash
docker compose exec -T frontend npx vite build --outDir /tmp/dist-check
```

Vite написав: `C:/Users/…/AppData/Local/Temp/dist-check/index.html`, а в проєкті з'явилась папка `frontend/C:` з файлами збірки.

**Причина:** Git Bash автоматично перетворює шляхи, схожі на Linux-шляхи (`/tmp/...`), на шляхи Windows (`C:/Users/…/Temp/...`) у параметрах програм — навіть для `docker`. У Linux-контейнері `C:/Users/…` — не повний, а відносний шлях, тож збірка лягла в `/app/C:/…`. А `/app` — це примонтована папка `frontend` з ПК.

**Виправлення:** папку прибрано (там була лише збірка). Для команд `docker` з Linux-шляхами в Git Bash — вимикати перетворення:

```bash
MSYS_NO_PATHCONV=1 docker compose exec -T frontend npx vite build --outDir /tmp/dist-check
```

У PowerShell такого перетворення немає.
