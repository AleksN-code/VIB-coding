"""Підключення до бази (app/db.py). Справжньої бази не потрібно: engine не підключається, доки його не попросять."""

import asyncio
import unittest

from sqlalchemy.pool import NullPool

from app import db


class EngineTest(unittest.TestCase):
    def tearDown(self):
        asyncio.run(db.close_db())
        db.engine = db.session_factory = None

    def test_neon_url_gets_psycopg_driver(self):
        self.assertEqual(
            db.sqlalchemy_url("postgresql://user:pass@host/db"),  # pragma: allowlist secret
            "postgresql+psycopg://user:pass@host/db",  # pragma: allowlist secret
        )

    def test_no_idle_connections_kept(self):
        # Сервер не засинає (будильник), тож з'єднання «про запас» не давали б заснути базі Neon
        db.setup_engine("postgresql://user:pass@localhost/db")  # pragma: allowlist secret
        self.assertIsInstance(db.engine.pool, NullPool)


if __name__ == "__main__":
    unittest.main()
