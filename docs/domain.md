# Власний домен

Сайт працює за власним доменом з HTTPS:

**https://car-finance.pp.ua**

Застосунок нікуди не переносили: він, як і раніше, працює на Render ([deploy.md](deploy.md)). Домен — лише нова, зрозуміла адреса.

| | |
|---|---|
| Технічна адреса Render | `https://car-finance-dccw.onrender.com` — перенаправляє на домен |
| Власний домен | `car-finance.pp.ua` (безкоштовна зона `.pp.ua`, реєстратор NIC.UA) |
| `www.car-finance.pp.ua` | перенаправляє на `car-finance.pp.ua` |
| NS-сервери | `ns10.uadns.com`, `ns11.uadns.com`, `ns12.uadns.com` (NIC.UA) |
| HTTPS | сертифікат від Render (Google Trust Services), TLS 1.3, продовжується автоматично |

## Маршрут запиту

```
браузер → домен → NS (де DNS-налаштування) → DNS-запис (куди вести) → Render → HTTPS → SaaS
```

```mermaid
flowchart LR
    U[Браузер] -->|car-finance.pp.ua?| NS[NS NIC.UA: ns10–12.uadns.com]
    NS -->|"@ A 216.24.57.1"| R[Render: балансувальник]
    R -->|HTTPS, сертифікат| S[Web Service: FastAPI + React + бот]
    S --> N[(Neon)]
```

- **Домен** — ім'я. Сам по собі не містить коду.
- **NS-сервери** — де зберігаються DNS-налаштування домену. У нас — сервери NIC.UA, тож записи редагуються в кабінеті NIC.UA.
- **DNS-записи** — правила: куди вести запит до домену.
- **Render** — де реально працює застосунок.

## Як підключали

1. **Реєстрація** `car-finance.pp.ua` у NIC.UA ([nic.ua/uk/order](https://nic.ua/uk/order)) і активація `.pp.ua` кодом (SMS або Telegram-бот @ppuabot).
2. **NS-сервери:** Домени → шестерня біля домену → NS-сервери → **Сервери імен NIC.UA**. Спершу в домену були «паркові» NS `parked1/parked2.uadns.com`.
3. **Render:** сервіс → Settings → Custom Domains → Add Custom Domain → `car-finance.pp.ua`, потім `www.car-finance.pp.ua`.
4. **DNS-записи в NIC.UA:** Сервери імен (NS) → шестерня → DNS-записи → Змінити.
5. **Verify** у Render → статуси **Verified** і **Certificate Issued** для обох доменів.
6. **Змінна `CANONICAL_HOST=car-finance.pp.ua`** у Render → Environment — щоб `www` і `onrender.com` перекидали браузер на основний домен.

## DNS-записи

| Ім'я | TTL | Тип | Значення | Навіщо |
|---|---|---|---|---|
| `@` | 14400 | A | `216.24.57.1` | сам домен → балансувальник Render (спільна адреса Render, не IP нашого контейнера) |
| `www` | 14400 | CNAME | `car-finance-dccw.onrender.com.` | `www` — псевдонім технічної адреси нашого сервісу |
| `mail` | 14400 | A | `135.181.41.169` | стандартний запис NIC.UA для пошти — не чіпали |
| `ftp` | 14400 | CNAME | `car-finance.pp.ua.` | стандартний запис NIC.UA — не чіпали, Render не заважає |
| `@` | 14400 | MX | `mail.car-finance.pp.ua.` (10) | пошта — не чіпали |

Записів AAAA (IPv6) і CAA немає — так і має бути для Render.

Render для кореня домену пропонує CNAME, але CNAME для `@` заборонений стандартом DNS — тому, як підказує й сам Render, для `@` — A-запис `216.24.57.1`.

DNS-записи — не секрет: їх може подивитися будь-хто.

## Як перевіряли DNS

На Windows — `nslookup`; і напряму на серверах NIC.UA (без кешу), і через публічні DNS Google та Cloudflare:

```powershell
nslookup -type=NS car-finance.pp.ua 8.8.8.8          # NS: ns10, ns11, ns12.uadns.com
nslookup -type=NS car-finance.pp.ua ns1.uadns.com    # те саме — у реєстрі зони .pp.ua
nslookup -type=A car-finance.pp.ua ns10.uadns.com    # 216.24.57.1 — напряму на сервері NIC.UA
nslookup -type=CNAME www.car-finance.pp.ua 8.8.8.8   # car-finance-dccw.onrender.com
nslookup -type=AAAA car-finance.pp.ua 8.8.8.8        # адреси немає — добре
```

Windows-версія `nslookup` не вміє записи CAA — їх перевіряли через DNS-over-HTTPS:

```powershell
curl "https://dns.google/resolve?name=car-finance.pp.ua&type=CAA"
```

На macOS / Linux (або в WSL) те саме — через `dig`:

```sh
dig NS car-finance.pp.ua +short                          # ns10, ns11, ns12.uadns.com
dig car-finance.pp.ua A +short                           # 216.24.57.1
dig @ns10.uadns.com car-finance.pp.ua A +short           # напряму на сервері NIC.UA, без кешу
dig @ns10.uadns.com www.car-finance.pp.ua CNAME +short   # car-finance-dccw.onrender.com.
```

Якщо сервер NIC.UA (`@ns10.uadns.com`) відповідає правильно, а публічні DNS ще ні — зона налаштована, треба лише зачекати (DNS propagation). Якщо `dig NS` показує `parked1/parked2.uadns.com` — у домену не вибрано **Сервери імен NIC.UA** (крок 2 вище), і замість сайту відкриватиметься паркова сторінка NIC.UA.

## HTTPS

| Перевірка | Результат |
|---|---|
| сертифікат | `CN=car-finance.pp.ua`, видав Google Trust Services (WE1), дійсний 14.12.2026 – 12.02.2027; Render продовжує сам |
| протокол | TLS 1.3 |
| `http://car-finance.pp.ua` | `301` → `https://car-finance.pp.ua/` |
| `https://www.car-finance.pp.ua` | `301` → `https://car-finance.pp.ua/` |
| `https://car-finance-dccw.onrender.com/cars/5?x=1` | `301` → `https://car-finance.pp.ua/cars/5?x=1` (шлях і параметри зберігаються) |
| заголовок `Strict-Transport-Security` | є |

Купувати сертифікат чи ставити certbot не потрібно — Render робить це сам.

## Одна адреса: `CANONICAL_HOST`

Cookie входу прив'язане до адреси: вхід на `onrender.com` і на домені — різні. Тому браузер з `www` і `*.onrender.com` перекидається на `car-finance.pp.ua` (`301`) — одна адреса, один вхід. Робить це `api/render_app.py`, якщо в Render задано `CANONICAL_HOST=car-finance.pp.ua`.

Без перенаправлення, на будь-якій адресі:

- `/api/telegram/webhook` — **бот лишився на `onrender.com`**: Telegram надсилає повідомлення туди. Якщо з доменом щось трапиться (DNS, продовження), бот працюватиме далі;
- `/api/ping`, `/api/health` і `/healthz` — перевірка роботи має відповідати сама, а не відсилати деінде.

Якщо домен перестане працювати — прибрати `CANONICAL_HOST` у Render, і сайт знову відкриватиметься на `onrender.com`.

## Production smoke test на домені

| Перевірка | Результат |
|---|---|
| `https://car-finance.pp.ua` — сторінка сайту | ✅ |
| `curl -I https://car-finance.pp.ua` | ✅ `200` |
| `GET /healthz`, `GET /api/health` (з перевіркою Neon) | ✅ `{"status":"ok"}` |
| без входу `/api/summary` | ✅ `401` |
| вхід, `GET /api/summary`, `GET /api/transactions` | ✅ `200` |
| `POST /api/transactions` → запис у Neon → видно в списку → видалено | ✅ |
| перенаправлення з `www`, `http://`, `onrender.com` | ✅ `301` |
| бот: webhook на `onrender.com`, черга порожня, підроблений запит → `403` | ✅ |
| телефон (375 і 360 px): сторінка не ширша за екран, таблиця прокручується сама | ✅ |

## Проблеми і як їх знайшли

| Проблема | Як знайшли | Виправлення |
|---|---|---|
| Verify не пройшов | `nslookup` через `8.8.8.8` і напряму в реєстрі `.pp.ua` — ще «паркові» NS: NIC.UA передає зміну NS у реєстр не миттєво | зачекати; Verify — лише коли нові NS і записи видно скрізь |
| у DNS — записи NIC.UA за замовчуванням: `@` і `www` → `135.181.41.169` (паркувальна сторінка) | запит напряму на `ns10.uadns.com` (там видно одразу, без кешу) | `@` → `216.24.57.1`, `www` → CNAME на Render |
| Render пропонував CNAME для `@` | — | для кореня домену — A-запис `216.24.57.1` |
| домен Verified, але **Certificate Error** | перевірили все, що перевіряє центр сертифікації: CAA для домену, `pp.ua` і `ua` — немає; відповіді DNS Google і Cloudflare однакові, без помилок; TCP-запит до NIC.UA працює; `pp.ua` у Public Suffix List (ліміти рахуються окремо для нашого домену). DNS правильний, а Render на запити до домену відповідав `409` — домен «застряг» у Render після першої невдалої спроби, коли DNS ще не оновився | видалити домен у Render і додати знову — сертифікат вийшов за кілька хвилин |
| `www` не працював | `https://www...` — з'єднання не встановлюється, `http://` — `409`: у Render доданий лише корінь | додати `www.car-finance.pp.ua` у Render |
| `www` показував сайт без перенаправлення — знову дві адреси й два входи | `curl -I https://www...` → `200` замість `301` | `CANONICAL_HOST` |
| `curl -I https://car-finance.pp.ua` → `405` | команда з уроку; `-I` — запит HEAD, а сторінки приймали лише GET | сторінки й перевірки роботи приймають HEAD |
| `/healthz` → `200`, але це була сторінка React, а не перевірка | `curl /healthz` повертав HTML | `/healthz` — друга адреса `/api/health` |
| на телефоні сторінка прокручувалась вбік; ім'я й роль у шапці — не по центру | вимір у Chromium з екраном телефона: сторінка 701 px на екрані 375 px; винний — прихований підпис для екранних читалок у таблиці ([DEBUG.md](../DEBUG.md), розділ 23) | `position: relative` для контейнера таблиці; центрування шапки на телефоні |

## Обмеження й на що зважати

- **Free Render:** сервіс «засинає» після 15 хвилин без запитів — перше відкриття сайту чекає до хвилини; домен цього не змінює. Удень його будить будильник (07:00–22:50, `/api/ping`), тож чекати доводиться лише вночі. Детальніше — [deploy.md](deploy.md#обмеження-безкоштовного-render).
- **Власних доменів на безкоштовному тарифі — 2**: `car-finance.pp.ua` і `www` — ліміт вичерпано (`2 / 2` у Render).
- **Продовження:** сервери імен NIC.UA — до 14.03.2027, автопродовження увімкнено; сам домен `.pp.ua` — до 14.12.2027, безкоштовний, але його треба продовжувати щороку. Якщо домен чи NS закінчаться, сайт на домені перестане відкриватися; `onrender.com` (без `CANONICAL_HOST`) і бот працюватимуть.
- **Оновлення DNS** — від хвилин до доби (TTL записів — 4 години); змінювати записи хаотично не варто — спершу перевірити, що реально віддає DNS.

## Скриншоти

Особисті дані на скриншотах закриті: email акаунта NIC.UA, номери замовлень, VIN і власник авто.

| | |
|---|---|
| Домен у NIC.UA | ![Домен у NIC.UA](../images/domain/01-nic-domain.png) |
| NS-сервери NIC.UA | ![NS-сервери](../images/domain/02-nic-ns.png) |
| DNS-записи | ![DNS-записи](../images/domain/03-nic-dns.png) |
| Render: Custom Domains — Verified, Certificate Issued | ![Custom Domains у Render](../images/domain/04-render-custom-domains.png) |
| SaaS за власним доменом | ![Сайт на car-finance.pp.ua](../images/domain/05-site-domain.png) |

## Безпека

- у Git немає `.env`, ключів, паролів і кодів активації домену; DNS-записи A, CNAME, NS — публічні, не секрет;
- на скриншотах закрито email, номери замовлень, VIN і власника авто; телефону, картки й PIN-коду підтримки на них немає;
- `CANONICAL_HOST` — не секрет (це адреса сайту).
