# Схема бази даних

База даних продукту для обліку витрат і продажу авто: її спільно використовують Telegram-бот (записує операції) і web-адмінка (показує їх через backend API).

- **Де:** [Neon](https://neon.tech) — PostgreSQL у хмарі.
- **Як код із нею працює:** через SQLAlchemy — моделі в [app/models.py](../app/models.py) (спільні для бота й API), підключення в [app/db.py](../app/db.py).
- **Як змінюється структура:** лише міграціями Alembic — [migrations/versions/](../migrations/versions/). Див. [Міграції](#міграції).
- **Чому схема саме така** — розділ Database в [architecture.md](architecture.md#database).

Цей файл — схема та документація бази, а не сама база.

## Діаграма

![Схема бази в dbdiagram](../images/dbdiagram.png)

Скріншот зроблено до появи таблиць `ai_analyses`, `car_photos`, `ai_actions` і `login_requests` (міграції `0004`–`0008`) — повна актуальна схема в блоці [DBML](#схема-в-коді-dbml) нижче.

## Таблиці

Вісім таблиць: чотири основні, `ai_analyses` для збережених AI-аналізів, `ai_actions` для дій AI-чату, `car_photos` для фото авто й `login_requests` для входу на сайт через Telegram. Майже в усіх є:

- `id` — унікальний номер запису, база призначає його сама;
- `created_at` — дата й час створення запису з часовим поясом, база ставить його сама.

### users — користувачі Telegram

Хто користується ботом. Запис з'являється автоматично, коли користувач уперше додає авто, переглядає свої авто або записує операцію. Якщо користувач змінив username чи ім'я в Telegram, бот оновлює їх при наступній дії.

| Поле | Тип | Обов'язкове | Опис |
|---|---|---|---|
| `id` | bigint | так | номер користувача в нашій базі |
| `telegram_id` | bigint | так, **унікальне** | id користувача в Telegram (`message.from_user.id`) |
| `username` | varchar(64) | ні | `@username` — є не в усіх |
| `first_name` | varchar(128) | ні | ім'я з профілю Telegram |
| `created_at` | timestamptz | так | коли користувач з'явився в базі |

`id` і `telegram_id` — різні поля: так база не залежить від Telegram, якщо з'явиться інший спосіб входу (наприклад, авторизація в адмінці).

### cars — авто

Авто, які користувач пригнав, ремонтує або продає. Додаються кнопкою «🚗 Додати авто» або командою `/addcar`.

| Поле | Тип | Обов'язкове | Опис |
|---|---|---|---|
| `id` | bigint | так | номер авто |
| `user_id` | bigint | так | → `users.id`, хто веде облік цього авто |
| `brand` | varchar(50) | так | марка, напр. BMW |
| `model` | varchar(50) | так | модель, напр. X5 |
| `year` | smallint | так | рік випуску |
| `vin` | varchar(17) | ні, **унікальне** | VIN-код; може бути ще невідомий, але два авто з однаковим VIN бути не можуть |
| `mileage` | integer | ні | пробіг, км; `CHECK`: від 0 до 2 000 000. Показується поруч із назвою й роком: «BMW X6 2020 · 125 000 км» |
| `created_at` | timestamptz | так | коли авто додали |

Статус «продано» окремо не зберігається: авто продане, якщо в нього є операція в категорії доходу «Продаж авто».

### categories — категорії операцій

Довідник, спільний для всіх користувачів. Заповнюють його міграції.

| Категорія | Тип |
|---|---|
| Купівля авто | витрата (`expense`) |
| Доставка | витрата |
| Розмитнення | витрата |
| Ремонт | витрата |
| Запчастини | витрата |
| Інше | витрата |
| Продаж авто | **дохід** (`income`) |

| Поле | Тип | Обов'язкове | Опис |
|---|---|---|---|
| `id` | integer | так | номер категорії |
| `name` | varchar(50) | так, **унікальне** | назва категорії |
| `type` | varchar(10) | так | `expense` — витрата, `income` — дохід; інших значень база не прийме |
| `created_at` | timestamptz | так | коли категорію додали |

Категорії — окрема таблиця, а не текст в операції: так не буде різнобою («ремонт», «Ремонт», «ремонт авто»), а суму по категорії легко порахувати. Тип операції (дохід чи витрата) визначає її категорія.

### transactions — фінансові операції

Кожна витрата чи продаж, які користувач записав у боті («💸 Додати витрату» / `/expense`, «💰 Продаж авто» / `/sell`).

| Поле | Тип | Обов'язкове | Опис |
|---|---|---|---|
| `id` | bigint | так | номер операції |
| `user_id` | bigint | так | → `users.id`, власник авто: операція належить тому, хто веде облік цього авто — і коли записана в боті, і в адмінці; якщо в адмінці змінити власника авто, його операції переходять разом з ним |
| `car_id` | bigint | ні | → `cars.id`, до якого авто належить; порожнє — загальна операція (бот зараз завжди просить обрати авто) |
| `category_id` | integer | так | → `categories.id`, категорія (а з нею — дохід чи витрата) |
| `operation_date` | date | так | **коли операція відбулася**; може бути раніше за `created_at` («заднім числом»), але не в майбутньому |
| `amount` | numeric(12, 2) | так | сума так, як її ввели, **завжди більше 0** |
| `currency` | varchar(3) | так | валюта введення: `UAH` або `USD` |
| `usd_rate` | numeric(10, 4) | так | офіційний курс НБУ (грн за $1) на `operation_date`, більше 0 |
| `amount_uah` | numeric(14, 2) | так | сума в гривнях за цим курсом |
| `amount_usd` | numeric(14, 2) | так | сума в доларах за цим курсом |
| `description` | text | ні | опис від користувача, напр. «заміна фар» |
| `created_at` | timestamptz | так | коли операцію записали в бота |

- Курс і суми в обох валютах **фіксуються в момент запису** й більше не змінюються. Підсумки рахуються з `amount_uah` і `amount_usd`.
- Гроші — `numeric`, а не `float`: рахуються точно, до копійки. Округлення до цілого — лише у відображенні (бот, адмінка).
- Правила на рівні бази (`CHECK`): `amount > 0`, `usd_rate > 0`, `currency in ('UAH', 'USD')`.
- Індекси: `(user_id, created_at)` — операції користувача; `operation_date` — сортування за датою операції; `(car_id, operation_date DESC, id DESC)` — операції одного авто сторінками, нові зверху (адмінка й бот).

### car_photos — головне фото авто

Одне фото на авто, спільне для сайту й бота. Окрема таблиця, а не колонка в `cars`: звичайні запити до авто (списки, підсумки) не тягнуть із бази сотні кілобайт картинок.

| Поле | Тип | Обов'язкове | Опис |
|---|---|---|---|
| `car_id` | bigint | так, **ключ** | → `cars.id`; одне фото на авто. Видалили авто — фото видаляється (`ON DELETE CASCADE`) |
| `content` | bytea | так | сам JPEG: зменшений до 1600 px, **без EXIF і геолокації** (обробка — `app/photos.py`) |
| `content_type` | varchar(32) | так | `image/jpeg` |
| `width`, `height` | integer | так | розмір після обробки, px |
| `size_bytes` | integer | так | розмір файлу (~50–400 КБ) |
| `updated_at` | timestamptz | так | коли фото змінили — для адреси `/api/cars/{id}/photo?v=…`, щоб браузер не показував старе фото з кешу |

Місце: 100 авто з фото — приблизно 30–40 МБ.

### ai_analyses — збережені AI-аналізи (Gemini)

Кожен запуск AI-аналізу зберігається; показується останній. Так аналіз видно одразу, без нового запиту до Gemini (квота й секунди очікування), і він спільний для адмінки й бота.

| Поле | Тип | Обов'язкове | Опис |
|---|---|---|---|
| `id` | bigint | так | номер аналізу |
| `scope` | varchar(10) | так | `car` — одне авто, `portfolio` — усі авто разом |
| `car_id` | bigint | для `car` | → `cars.id`; видалили авто — його аналізи видаляються (`ON DELETE CASCADE`) |
| `user_id` | bigint | ні | для `portfolio`: чиї авто аналізували (бот — свої); порожнє — усі авто всіх користувачів (адмінка). → `users.id`, `ON DELETE CASCADE` |
| `model` | varchar(64) | так | якою моделлю Gemini зроблено (основна чи запасна) |
| `facts` | jsonb | так | цифри, пораховані backend-ом у SQL: витрати, дохід, прибуток, ціна беззбитковості, категорії з сумами й частками, чи записано купівлю |
| `result` | jsonb | так | перевірена відповідь моделі: `summary`, `categories`, `risks`, `advice` |
| `data_version` | varchar(64) | так | відбиток (SHA-256) вхідних даних: інший — операції змінилися після аналізу |
| `created_at` | timestamptz | так | коли зроблено аналіз |

- `CHECK`: `scope in ('car', 'portfolio')`; аналіз `car` — завжди з `car_id`, `portfolio` — без нього.
- Індекси: `(car_id, created_at DESC)` — останній аналіз авто; `(scope, user_id, created_at DESC)` — останній аналіз усіх авто.
- `jsonb`, а не окремі колонки: структура відповіді AI може розвиватися (нові поля), а читається вона завжди цілим документом.

### ai_actions — дії AI-чату: чернетки й журнал

AI-чат не змінює операції сам: він створює тут **чернетку** дії (`pending`), а людина підтверджує чи скасовує її кнопкою на картці. Підтверджену дію backend виконує звичайною логікою (`app/services.py`) і записує результат сюди ж. Тому таблиця — водночас і чернетки, і журнал дій (audit log). Детально — [AI_ACTIONS_NOTES.md](../AI_ACTIONS_NOTES.md).

| Поле | Тип | Обов'язкове | Опис |
|---|---|---|---|
| `id` | bigint | так | номер дії — його показує картка й передають кнопки |
| `thread_id` | varchar(64) | так | розмова AI-чату, у якій запропоновано дію |
| `action_type` | varchar(32) | так | `create_expense` — нова витрата, `update_transaction` — зміна витрати, `delete_transaction` — видалення витрати |
| `payload` | jsonb | так | дані дії — рівно ті поля, які отримає `app/services.py`: авто, категорія, дата, сума, валюта, опис; для зміни — ще й номер операції, для видалення — лише номер операції |
| `previous` | jsonb | ні | для зміни й видалення: якою операція була на момент пропозиції. Перед виконанням backend порівнює з нею операцію в базі; для видаленої операції тут лишаються її повні дані |
| `status` | varchar(12) | так | `pending` → `confirmed` / `cancelled` / `failed` / `expired` |
| `source` | varchar(8) | так | `web` — адмінка, `bot` — Telegram-бот: підтвердити можна лише там, де запропоновано |
| `user_id` | bigint | ні | користувач бота, з яким розмовляв AI; для адмінки — порожнє |
| `car_id` | bigint | ні | авто дії — для пошуку в журналі |
| `transaction_id` | bigint | ні | операція: яку змінюють чи видаляють, або створена після підтвердження |
| `warning` | text | ні | попередження на картці: авто вже продано, можливий дубль |
| `result` | text | ні | що зроблено: «створено операцію #N», «нічого не записано», «змінено вручну → дія #N» |
| `error` | text | ні | чому не виконано (`failed`, `expired`) |
| `created_at` | timestamptz | так | коли AI запропонував |
| `expires_at` | timestamptz | так | до коли можна підтвердити: `created_at` + 30 хв |
| `decided_at` | timestamptz | ні | коли людина вирішила (чи коли чернетка застаріла) |

- `CHECK`: дозволені лише ці три `action_type`, п'ять `status` і два `source` — іншу дію база не прийме, навіть якщо в коді буде помилка.
- **Без зовнішніх ключів** на `cars`, `transactions` і `users` — свідомо: журнал має пережити видалення авто чи операції. Номери в ньому — «що було на момент дії».
- Індекси: `(thread_id, status)` — чернетки розмови, які треба замінити новою пропозицією; `(created_at DESC)` — журнал, останні спершу.
- Записи не видаляються: застарілі чернетки лише переходять у `expired`.

### login_requests — вхід на сайт через Telegram

Сайт сам не знає, хто людина в Telegram, тому вхід підтверджується в боті: сайт створює тут запит, бот закріплює його за акаунтом і після «Підтвердити вхід» позначає `confirmed`, а сайт (лише той браузер, що почав вхід) отримує сесію. Таблиця потрібна, бо сайт (API) і бот — різні контейнери: спільна в них лише база. Детально — [security.md](security.md#вхід-на-сайт-через-telegram-і-ролі).

| Поле | Тип | Обов'язкове | Опис |
|---|---|---|---|
| `id` | bigint | так | номер запиту — його передає кнопка в боті |
| `token_hash` | varchar(64) | так | SHA-256 секрету з посилання `t.me/<бот>?start=login_<секрет>`; унікальний |
| `browser_hash` | varchar(64) | так | SHA-256 секрету браузера (cookie `HttpOnly`) — сесію отримає лише цей браузер |
| `check_code` | varchar(8) | так | код перевірки з 4 цифр — однаковий на сайті й у боті |
| `status` | varchar(12) | так | `pending` → `confirmed` / `rejected`; `confirmed` → `used`, коли сайт отримав сесію |
| `user_id` | bigint | ні | → `users.id`: хто відкрив посилання в боті (підтвердити може лише він); `ON DELETE CASCADE` |
| `created_at` | timestamptz | так | коли сайт почав вхід |
| `expires_at` | timestamptz | так | до коли діє: `created_at` + 5 хв |
| `decided_at` | timestamptz | ні | коли натиснули «Підтвердити» чи «Це не я» |

- Самих секретів у базі немає — лише їхні SHA-256: з бази не можна дістати ні посилання, ні «квиток» браузера.
- `CHECK`: `status in ('pending', 'confirmed', 'rejected', 'used')`; «застарілий» — не статус, а `expires_at` у минулому.
- Запити, старші за добу, видаляються під час нового входу.

## Зв'язки між таблицями

| Зв'язок | Тип | Що означає |
|---|---|---|
| `cars` → `ai_analyses` | один до багатьох | у авто багато аналізів, показується останній |
| `cars` → `car_photos` | один до одного, **необов'язковий** | в авто щонайбільше одне головне фото |
| `users` → `ai_analyses` | один до багатьох, **необов'язковий** | аналізи «усіх авто» користувача бота |
| `users` → `login_requests` | один до багатьох, **необов'язковий** | запити на вхід на сайт; поки посилання не відкрили в боті, користувача ще немає |
| `users` → `cars` | один до багатьох | один користувач веде облік багатьох авто; кожне авто має одного власника запису |
| `users` → `transactions` | один до багатьох | один користувач записує багато операцій; кожна операція — рівно одного користувача |
| `cars` → `transactions` | один до багатьох, **необов'язковий** | на одне авто — багато витрат і (після продажу) один дохід; операція може бути й без авто |
| `categories` → `transactions` | один до багатьох | в одній категорії багато операцій; кожна операція — рівно в одній категорії |

Зв'язки зроблені через зовнішні ключі (`FOREIGN KEY`): база не дасть записати операцію з неіснуючим користувачем, авто чи категорією.

**Калькуляція авто** (кожне авто — окремо, інші авто не враховуються):

- витрати = сума `amount_uah` (і `amount_usd`) операцій авто з категоріями типу `expense`;
- дохід = сума операцій авто з категорією типу `income` («Продаж авто»);
- прибуток = дохід − витрати (показується лише після продажу).

## Міграції

Структуру бази змінює лише [Alembic](https://alembic.sqlalchemy.org): кожна зміна — окремий файл у [migrations/versions/](../migrations/versions/), який лежить у Git.

| Міграція | Що робить |
|---|---|
| `0001_initial` | початкова схема: 4 таблиці й 6 категорій витрат |
| `0002_income_currency_date` | тип категорії й «Продаж авто»; у `transactions` — дата операції, валюта, курс НБУ, суми в грн і $. Наявні операції стали гривневими з датою запису й курсом НБУ на неї |
| `0003_transactions_car_index` | індекс `ix_transactions_car_date (car_id, operation_date DESC, id DESC)`: фільтр і сторінки операцій авто рахуються в SQL швидко, без перегляду всієї таблиці |
| `0004_ai_analyses` | таблиця `ai_analyses` для збережених AI-аналізів (Gemini) |
| `0005_car_mileage_photo` | `cars.mileage` (пробіг, км) і таблиця `car_photos` для головного фото авто |
| `0006_ai_actions` | таблиця `ai_actions` — чернетки й журнал дій AI-чату (нова витрата, зміна витрати) |
| `0007_ai_actions_delete` | новий тип дії `delete_transaction` — видалення витрати з підтвердженням. Відкат спершу прибирає такі записи, бо старе правило `CHECK` їх не дозволяє |
| `0008_login_requests` | таблиця `login_requests` — вхід на сайт через Telegram-бота |

Команди (у Docker):

```powershell
docker compose run --rm migrate                          # застосувати всі нові міграції (alembic upgrade head)
docker compose run --rm migrate alembic current          # яка версія схеми в базі
docker compose run --rm migrate alembic history          # список міграцій
docker compose run --rm migrate alembic check            # чи збігаються моделі в коді з базою
```

`docker compose up` запускає `migrate` автоматично перед ботом і API.

Нова міграція після зміни `app/models.py`:

```powershell
docker compose run --rm migrate alembic revision --autogenerate -m "опис зміни"
```

Згенерований файл треба переглянути перед застосуванням — автогенерація не завжди правильно розуміє перейменування чи заповнення даних.

## Схема в коді (DBML)

Код для [dbdiagram.io](https://dbdiagram.io/d), з якого зроблено діаграму вище. Копіюйте **тільки вміст блоку** — без рядків із ` ``` `, інакше dbdiagram покаже помилку `Expect an identifier`.

```dbml
Project car_finance_bot {
  database_type: 'PostgreSQL'
  Note: 'Облік фінансових операцій під час пригону, ремонту та продажу авто: Telegram-бот + web-адмінка'
}

Table users {
  id bigint [pk, increment]
  telegram_id bigint [not null, unique, note: 'id користувача в Telegram (message.from_user.id)']
  username varchar(64) [note: '@username, може бути відсутній']
  first_name varchar(128)
  created_at timestamptz [not null, default: `now()`]

  Note: 'Користувачі Telegram, які надсилали боту операції'
}

Table cars {
  id bigint [pk, increment]
  user_id bigint [not null, ref: > users.id, note: 'власник запису — хто веде облік цього авто']
  brand varchar(50) [not null, note: 'марка, напр. BMW']
  model varchar(50) [not null, note: 'модель, напр. X5']
  year smallint [not null, note: 'рік випуску']
  vin varchar(17) [unique, note: 'VIN-код, 17 символів; може бути ще невідомий']
  mileage integer [note: 'пробіг, км; 0 … 2 000 000']
  created_at timestamptz [not null, default: `now()`]

  Note: 'Авто, які користувач пригнав, ремонтує або продає'
}

Table categories {
  id integer [pk, increment]
  name varchar(50) [not null, unique, note: 'Купівля авто, Доставка, Розмитнення, Ремонт, Запчастини, Інше, Продаж авто']
  type varchar(10) [not null, default: 'expense', note: 'expense — витрата, income — дохід']
  created_at timestamptz [not null, default: `now()`]

  Note: 'Довідник категорій, спільний для всіх користувачів'
}

Table transactions {
  id bigint [pk, increment]
  user_id bigint [not null, ref: > users.id, note: 'власник авто, до якого належить операція']
  car_id bigint [ref: > cars.id, note: 'до якого авто належить; порожнє — загальна операція']
  category_id integer [not null, ref: > categories.id, note: 'категорія — визначає дохід чи витрата']
  operation_date date [not null, note: 'коли операція відбулася']
  amount numeric(12, 2) [not null, note: 'сума у валюті введення, завжди > 0']
  currency varchar(3) [not null, note: 'UAH або USD']
  usd_rate numeric(10, 4) [not null, note: 'курс НБУ, грн за $1, на operation_date']
  amount_uah numeric(14, 2) [not null, note: 'сума в гривнях']
  amount_usd numeric(14, 2) [not null, note: 'сума в доларах']
  description text [note: 'опис від користувача, напр. "заміна фар"']
  created_at timestamptz [not null, default: `now()`, note: 'коли записали в бота']

  indexes {
    (user_id, created_at) [name: 'ix_transactions_user_created']
    operation_date [name: 'ix_transactions_operation_date']
    (car_id, operation_date, id) [name: 'ix_transactions_car_date', note: 'operation_date і id — DESC']
  }

  Note: 'Фінансові операції: витрати на авто й дохід від продажу'
}

Table car_photos {
  car_id bigint [pk, ref: - cars.id, note: 'одне фото на авто; ON DELETE CASCADE']
  content bytea [not null, note: 'JPEG до 1600 px, без EXIF і геолокації']
  content_type varchar(32) [not null]
  width integer [not null]
  height integer [not null]
  size_bytes integer [not null]
  updated_at timestamptz [not null, default: `now()`]

  Note: 'Головне фото авто — спільне для сайту й бота'
}

Table ai_analyses {
  id bigint [pk, increment]
  scope varchar(10) [not null, note: 'car — одне авто, portfolio — усі авто']
  car_id bigint [ref: > cars.id, note: 'для scope = car; ON DELETE CASCADE']
  user_id bigint [ref: > users.id, note: 'для portfolio: чиї авто; порожнє — усі (адмінка); ON DELETE CASCADE']
  model varchar(64) [not null, note: 'модель Gemini, яка відповіла']
  facts jsonb [not null, note: 'цифри з SQL, на які спирається аналіз']
  result jsonb [not null, note: 'перевірена відповідь моделі']
  data_version varchar(64) [not null, note: 'відбиток вхідних даних']
  created_at timestamptz [not null, default: `now()`]

  indexes {
    (car_id, created_at) [name: 'ix_ai_analyses_car', note: 'created_at — DESC']
    (scope, user_id, created_at) [name: 'ix_ai_analyses_portfolio', note: 'created_at — DESC']
  }

  Note: 'Збережені AI-аналізи (Gemini): показується останній'
}

Table ai_actions {
  id bigint [pk, increment]
  thread_id varchar(64) [not null, note: 'розмова AI-чату']
  action_type varchar(32) [not null, note: 'create_expense | update_transaction | delete_transaction']
  payload jsonb [not null, note: 'рівно ті поля, які отримає app/services.py']
  previous jsonb [note: 'операція на момент пропозиції (зміна, видалення)']
  status varchar(12) [not null, default: 'pending', note: 'pending | confirmed | cancelled | failed | expired']
  source varchar(8) [not null, note: 'web | bot']
  user_id bigint [note: 'користувач бота; без FK — журнал переживає видалення']
  car_id bigint [note: 'без FK']
  transaction_id bigint [note: 'без FK']
  warning text
  result text
  error text
  created_at timestamptz [not null, default: `now()`]
  expires_at timestamptz [not null, note: 'created_at + 30 хв']
  decided_at timestamptz

  indexes {
    (thread_id, status) [name: 'ix_ai_actions_thread_status']
    created_at [name: 'ix_ai_actions_created', note: 'DESC']
  }

  Note: 'Дії AI-чату: чернетки (pending) і журнал рішень'
}

Table login_requests {
  id bigint [pk, increment]
  token_hash varchar(64) [not null, unique, note: 'SHA-256 секрету з посилання на бота']
  browser_hash varchar(64) [not null, note: 'SHA-256 секрету браузера (cookie HttpOnly)']
  check_code varchar(8) [not null, note: 'код перевірки — однаковий на сайті й у боті']
  status varchar(12) [not null, default: 'pending', note: 'pending | confirmed | rejected | used']
  user_id bigint [ref: > users.id, note: 'хто відкрив посилання в боті; ON DELETE CASCADE']
  created_at timestamptz [not null, default: `now()`]
  expires_at timestamptz [not null, note: 'created_at + 5 хв']
  decided_at timestamptz

  Note: 'Вхід на сайт через Telegram-бота'
}
```
