"""Правила перевірки даних (app/rules.py) — спільні для бота й сайту."""

import unittest
from datetime import date, timedelta
from decimal import Decimal

from app import rules
from app.errors import ValidationError


class AmountTest(unittest.TestCase):
    def test_correct_amount(self):
        self.assertEqual(rules.check_amount(Decimal("1500.50")), Decimal("1500.50"))

    def test_zero_negative_and_too_big(self):
        for amount in (Decimal("0"), Decimal("-5"), rules.MAX_AMOUNT + 1):
            with self.subTest(amount=amount), self.assertRaises(ValidationError):
                rules.check_amount(amount)

    def test_more_than_two_decimals(self):
        with self.assertRaises(ValidationError):
            rules.check_amount(Decimal("10.555"))

    def test_not_a_number(self):
        for amount in (Decimal("NaN"), Decimal("Infinity"), 100):
            with self.subTest(amount=amount), self.assertRaises(ValidationError):
                rules.check_amount(amount)


class CarTest(unittest.TestCase):
    def test_trims_and_uppercases_vin(self):
        self.assertEqual(
            rules.check_car("  Audi ", " Q7 ", 2018, " wauzzz4m0jd000001 "),
            ("Audi", "Q7", 2018, "WAUZZZ4M0JD000001"),
        )

    def test_vin_is_optional(self):
        self.assertIsNone(rules.check_car("Audi", "Q7", 2018, "  ")[3])

    def test_bad_vin(self):
        # 16 символів; літера O заборонена у VIN
        for vin in ("WAUZZZ4M0JD00000", "WAUZZZ4M0JD00000O"):
            with self.subTest(vin=vin), self.assertRaises(ValidationError):
                rules.check_car("Audi", "Q7", 2018, vin)

    def test_empty_brand_and_bad_year(self):
        with self.assertRaises(ValidationError):
            rules.check_car(" ", "Q7", 2018, None)
        with self.assertRaises(ValidationError):
            rules.check_car("Audi", "Q7", 1900, None)
        with self.assertRaises(ValidationError):
            rules.check_car("Audi", "Q7", rules.kyiv_today().year + 2, None)


class OtherFieldsTest(unittest.TestCase):
    def test_operation_date(self):
        today = rules.kyiv_today()
        self.assertEqual(rules.check_operation_date(today), today)
        with self.assertRaises(ValidationError):
            rules.check_operation_date(today + timedelta(days=1))  # на майбутнє немає курсу НБУ
        with self.assertRaises(ValidationError):
            rules.check_operation_date(date(1999, 12, 31))

    def test_currency_and_type(self):
        self.assertEqual(rules.check_currency("USD"), "USD")
        self.assertEqual(rules.check_operation_type("expense"), "expense")
        with self.assertRaises(ValidationError):
            rules.check_currency("EUR")
        with self.assertRaises(ValidationError):
            rules.check_operation_type("other")

    def test_description(self):
        self.assertIsNone(rules.check_description("   "))
        self.assertEqual(rules.check_description(" Шини "), "Шини")
        with self.assertRaises(ValidationError):
            rules.check_description("x" * (rules.MAX_DESCRIPTION_LENGTH + 1))

    def test_mileage(self):
        self.assertIsNone(rules.check_mileage(None))
        self.assertEqual(rules.check_mileage(125000), 125000)
        for mileage in (-1, rules.MAX_MILEAGE + 1, True, 12.5):
            with self.subTest(mileage=mileage), self.assertRaises(ValidationError):
                rules.check_mileage(mileage)


if __name__ == "__main__":
    unittest.main()
