"""Вхід на сайт і сесії (api/auth.py): підпис, строк дії, ролі, довжина пароля."""

import time
import unittest
from unittest import mock

from api import auth

# Тестовий пароль — не справжній ADMIN_PASSWORD (його в тестах немає)
TEST_PASSWORD = "test-password-for-unit-tests"  # pragma: allowlist secret


class AuthTest(unittest.TestCase):
    def setUp(self):
        auth._failed_at.clear()
        auth.configure(TEST_PASSWORD, admin_ids="111, 222")

    def tearDown(self):
        auth._failed_at.clear()
        auth.configure(None)

    def test_password_length(self):
        auth.configure("short")
        self.assertIsNotNone(auth.problem())
        auth.configure("x" * 10, min_length=auth.PRODUCTION_MIN_PASSWORD_LENGTH)
        self.assertIsNotNone(auth.problem())  # на сервері — щонайменше 16 символів
        auth.configure(None)
        self.assertIsNotNone(auth.problem())
        auth.configure("x" * 16, min_length=auth.PRODUCTION_MIN_PASSWORD_LENGTH)
        self.assertIsNone(auth.problem())

    def test_admin_ids(self):
        self.assertEqual(auth.parse_admin_ids(" 1, 2 ,abc,, 3"), frozenset({1, 2, 3}))
        self.assertEqual(auth.parse_admin_ids(None), frozenset())

    def test_password_session_is_admin(self):
        session = auth.read_session(auth.new_session())
        self.assertTrue(session.is_admin)
        self.assertTrue(session.via_password)
        self.assertIsNone(session.owner_id)  # адміністратор бачить усе

    def test_telegram_sessions_and_roles(self):
        user = auth.read_session(auth.new_session(user_id=5, telegram_id=999))
        self.assertFalse(user.is_admin)
        self.assertEqual(user.owner_id, 5)  # звичайний користувач — лише свої дані
        admin = auth.read_session(auth.new_session(user_id=6, telegram_id=111))
        self.assertTrue(admin.is_admin)

    def test_tampered_session(self):
        token = auth.new_session(user_id=5, telegram_id=999)
        expires, nonce, _user, telegram, signature = token.split(".")
        forged = ".".join([expires, nonce, "6", telegram, signature])  # чужий user_id зі старим підписом
        self.assertIsNone(auth.read_session(forged))
        self.assertIsNone(auth.read_session("not-a-session"))
        self.assertIsNone(auth.read_session(None))

    def test_new_password_cancels_sessions(self):
        token = auth.new_session()
        auth.configure("another-test-password-123")
        self.assertIsNone(auth.read_session(token))

    def test_expired_session(self):
        token = auth.new_session()
        with mock.patch("api.auth.time.time", return_value=time.time() + auth.SESSION_SECONDS + 1):
            self.assertIsNone(auth.read_session(token))

    def test_without_password_nobody_logs_in(self):
        token = auth.new_session()
        auth.configure(None)
        self.assertIsNone(auth.read_session(token))
        self.assertFalse(auth.check_password(""))

    def test_check_password_and_attempt_limit(self):
        self.assertTrue(auth.check_password(TEST_PASSWORD))
        for _ in range(auth.MAX_FAILED - 1):
            self.assertFalse(auth.check_password("wrong"))
        self.assertFalse(auth.too_many_attempts())
        auth.check_password("wrong")
        self.assertTrue(auth.too_many_attempts())


if __name__ == "__main__":
    unittest.main()
