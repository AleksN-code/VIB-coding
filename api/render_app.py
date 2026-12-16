"""Сайт на хостингу (Render): один сервер віддає і API, і зібраний React.

Локально React працює окремо (Vite dev-сервер, порт 5173) і пересилає /api/... на FastAPI.
На Render — один Web Service: React заздалегідь зібраний у статичні файли (npm run build →
frontend/dist), і їх віддає той самий FastAPI. Тому сайт і API на одній адресі —
cookie входу працюють так само, як локально, без CORS.

Основна адреса — CANONICAL_HOST (власний домен): браузер з www і *.onrender.com перекидається на неї.

Запуск (Dockerfile.render):
    uvicorn api.render_app:app --host 0.0.0.0 --port $PORT
"""

import os
from pathlib import Path

from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from api.main import app
from app import telegram_webhook

# Зібраний React. У Docker-образі — /bot/frontend/dist (див. Dockerfile.render)
DIST = Path(os.getenv("FRONTEND_DIST") or Path(__file__).resolve().parent.parent / "frontend" / "dist").resolve()
INDEX = DIST / "index.html"
if not INDEX.is_file():
    raise RuntimeError(f"Не знайдено зібраний React: {INDEX}. Спершу: npm run build у папці frontend.")

# JS і CSS — з хешем у назві (index-CRruiWdF.js): нова версія = нова назва
app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")

# Заголовки безпеки для кожної відповіді
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",  # браузер не «вгадує» тип файлу
    "X-Frame-Options": "DENY",  # сайт не можна вбудувати в чужу сторінку (clickjacking)
    "Referrer-Policy": "same-origin",  # адреса сторінки не передається іншим сайтам
    "Strict-Transport-Security": "max-age=31536000",  # браузер ходить на сайт лише через HTTPS
}


@app.middleware("http")
async def static_headers(request: Request, call_next):
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if request.url.path.startswith("/assets/"):
        # Файли з хешем у назві не змінюються — браузер може тримати їх у кеші рік
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response


# Основна адреса сайту (власний домен), наприклад car-finance.pp.ua — змінна CANONICAL_HOST у Render.
# Браузер з інших адрес (www, *.onrender.com) перекидається на неї: одна адреса — один вхід
# (cookie входу прив'язане до адреси). Не задано — перенаправлення вимкнено.
CANONICAL_HOST = (os.getenv("CANONICAL_HOST") or "").strip().lower().removeprefix("https://").removeprefix("http://").strip("/")
# Ці адреси працюють на будь-якому імені без перенаправлення: Telegram надсилає повідомлення
# на onrender.com, а перевірка роботи має відповідати сама, а не відсилати деінде
NO_REDIRECT_PATHS = {telegram_webhook.WEBHOOK_PATH, "/api/health", "/healthz", "/api/ping"}


@app.middleware("http")
async def canonical_host(request: Request, call_next):
    host = (request.url.hostname or "").lower()
    if (
        CANONICAL_HOST
        and host != CANONICAL_HOST
        and request.method in ("GET", "HEAD")
        and request.url.path not in NO_REDIRECT_PATHS
    ):
        query = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(f"https://{CANONICAL_HOST}{request.url.path}{query}", status_code=301)
    return await call_next(request)


# Реєструється після всіх /api/... з api.main, тому не перехоплює їх.
# HEAD — для curl -I і сервісів моніторингу
@app.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
async def react_app(path: str):
    if path == "api" or path.startswith("api/"):
        return JSONResponse(status_code=404, content={"detail": "Not Found"})
    file = (DIST / path).resolve()
    # Лише файли всередині dist — запит на кшталт /../../etc/passwd сюди не пройде
    if path and file.is_file() and DIST in file.parents:
        return FileResponse(file)
    # Усі інші адреси — сторінка React; no-cache: після деплою браузер одразу бере нову версію
    return FileResponse(INDEX, headers={"Cache-Control": "no-cache"})
