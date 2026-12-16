"""Сайт, як на Render (api/render_app.py): сторінки React, іконки, перевірка роботи,
перенаправлення на основний домен, захист /api/... без входу.

Справжній React не збираємо — тимчасова папка з кількома файлами замість frontend/dist.
База не потрібна: перевірка бази (/api/health) підмінена.
"""

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

DOMAIN = "car-finance.test"
_dist: Path | None = None
_old_env: dict[str, str | None] = {}
render_app = None
auth = None


def setUpModule():
    global _dist, render_app, auth
    _dist = Path(tempfile.mkdtemp(prefix="dist-"))
    (_dist / "assets").mkdir()
    (_dist / "index.html").write_text("<!doctype html><title>Car Finance</title>", encoding="utf-8")
    (_dist / "assets" / "index-abc123.js").write_text("console.log('ok')", encoding="utf-8")
    (_dist / "favicon.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8")

    # render_app читає ці змінні під час імпорту — задаємо до нього
    for name, value in {"FRONTEND_DIST": str(_dist), "CANONICAL_HOST": f"https://{DOMAIN}/"}.items():
        _old_env[name] = os.environ.get(name)
        os.environ[name] = value
    from api import auth as auth_module
    from api import render_app as app_module

    render_app, auth = app_module, auth_module


def tearDownModule():
    for name, value in _old_env.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    shutil.rmtree(_dist, ignore_errors=True)


class SiteTest(unittest.TestCase):
    def setUp(self):
        auth.configure(None)  # без пароля: жодна сесія не дійсна
        # Без `with`: lifespan (база, бот) не запускається
        self.site = TestClient(render_app.app, base_url=f"https://{DOMAIN}")

    def test_canonical_host_is_normalized(self):
        self.assertEqual(render_app.CANONICAL_HOST, DOMAIN)

    def test_react_pages_and_files(self):
        page = self.site.get("/cars")
        self.assertEqual(page.status_code, 200)
        self.assertIn("text/html", page.headers["content-type"])
        self.assertEqual(page.headers["cache-control"], "no-cache")  # після деплою — одразу нова версія

        icon = self.site.get("/favicon.svg")
        self.assertEqual(icon.headers["content-type"], "image/svg+xml")  # іконка, а не сторінка сайту

        script = self.site.get("/assets/index-abc123.js")
        self.assertIn("immutable", script.headers["cache-control"])

    def test_security_headers(self):
        headers = self.site.get("/").headers
        self.assertEqual(headers["x-frame-options"], "DENY")
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertIn("max-age", headers["strict-transport-security"])

    def test_files_outside_dist_are_not_served(self):
        page = self.site.get("/..%2f..%2fetc%2fpasswd")
        self.assertIn("text/html", page.headers["content-type"])
        self.assertNotIn("root:", page.text)

    def test_head_requests(self):
        self.assertEqual(self.site.head("/").status_code, 200)  # curl -I

    def test_api_requires_login(self):
        for path in ("/api/cars", "/api/transactions", "/api/summary"):
            with self.subTest(path=path):
                self.assertEqual(self.site.get(path).status_code, 401)

    def test_health_works_on_any_host(self):
        with mock.patch("app.db.check_db", new=mock.AsyncMock()):
            for host in (DOMAIN, "car-finance-dccw.onrender.com"):
                site = TestClient(render_app.app, base_url=f"https://{host}")
                for path in ("/api/health", "/healthz"):
                    with self.subTest(host=host, path=path):
                        answer = site.get(path, follow_redirects=False)
                        self.assertEqual(answer.status_code, 200)
                        self.assertEqual(answer.json(), {"status": "ok"})

    def test_ping_works_without_database_and_login(self):
        # Render (Health Check Path) і будильник смикають її постійно — база не повинна прокидатися
        with mock.patch("app.db.check_db", new=mock.AsyncMock()) as check_db:
            for host in (DOMAIN, "car-finance-dccw.onrender.com", "10.0.0.5"):
                site = TestClient(render_app.app, base_url=f"http://{host}")
                with self.subTest(host=host):
                    answer = site.get("/api/ping", follow_redirects=False)
                    self.assertEqual(answer.status_code, 200)
                    self.assertEqual(answer.json(), {"status": "ok"})
                    self.assertEqual(site.head("/api/ping").status_code, 200)
        check_db.assert_not_called()

    def test_other_hosts_redirect_to_domain(self):
        for host in (f"www.{DOMAIN}", "car-finance-dccw.onrender.com"):
            site = TestClient(render_app.app, base_url=f"http://{host}")
            with self.subTest(host=host):
                answer = site.get("/cars?id=5", follow_redirects=False)
                self.assertEqual(answer.status_code, 301)
                self.assertEqual(answer.headers["location"], f"https://{DOMAIN}/cars?id=5")


if __name__ == "__main__":
    unittest.main()
