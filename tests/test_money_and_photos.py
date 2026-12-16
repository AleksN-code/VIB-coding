"""Перерахунок валют (app/nbu.py), сума й валюта в діях AI (app/ai_actions.py), фото (app/photos.py)."""

import io
import unittest
from decimal import Decimal

from PIL import Image

from app import ai_actions, nbu, photos
from app.errors import ValidationError


class CurrencyTest(unittest.TestCase):
    def test_uah_to_usd(self):
        self.assertEqual(nbu.to_uah_usd(Decimal("4150"), "UAH", Decimal("41.5")), (Decimal("4150"), Decimal("100.00")))

    def test_usd_to_uah_rounds_to_cents(self):
        self.assertEqual(nbu.to_uah_usd(Decimal("10"), "USD", Decimal("41.12345")), (Decimal("411.23"), Decimal("10")))

    def test_unknown_currency(self):
        with self.assertRaises(ValueError):
            nbu.to_uah_usd(Decimal("1"), "EUR", Decimal("1"))


class AiActionWordsTest(unittest.TestCase):
    """AI не може вигадати суму чи валюту — лише ті, що назвала людина."""

    def test_numbers_in_text(self):
        self.assertEqual(ai_actions._numbers("1 500 грн"), {Decimal("1500")})
        self.assertEqual(ai_actions._numbers("99,50"), {Decimal("99.50")})
        self.assertIn(Decimal("2000"), ai_actions._numbers("2к"))
        self.assertIn(Decimal("1500.0"), ai_actions._numbers("1.5 тис"))

    def test_named_amount_and_currency_pass(self):
        ai_actions._check_said("заправка 1500 грн", Decimal("1500"), "UAH")
        ai_actions._check_said("3000 грн порівну на 3 авто", Decimal("1000"), "UAH")  # частка названої суми

    def test_invented_amount_fails(self):
        with self.assertRaises(ai_actions.ToolInputError):
            ai_actions._check_said("заправка 1500 грн", Decimal("1700"))

    def test_missing_or_other_currency_fails(self):
        with self.assertRaises(ai_actions.ToolInputError):
            ai_actions._check_said("заправка 1500", currency="UAH")
        with self.assertRaises(ai_actions.ToolInputError):
            ai_actions._check_said("заправка 100 доларів", currency="UAH")


def _jpeg_with_gps() -> bytes:
    image = Image.new("RGB", (3000, 1500), "red")
    exif = Image.Exif()
    exif[0x8825] = {1: "N", 2: (50.0, 27.0, 0.0)}  # GPSInfo — геолокація
    out = io.BytesIO()
    image.save(out, format="JPEG", exif=exif)
    return out.getvalue()


class PhotoTest(unittest.TestCase):
    def test_photo_is_resized_and_location_removed(self):
        source = _jpeg_with_gps()
        self.assertIn(0x8825, Image.open(io.BytesIO(source)).getexif())  # у вихідному фото геолокація є

        photo = photos.process_photo(source)
        self.assertEqual(photo.content_type, "image/jpeg")
        self.assertLessEqual(max(photo.width, photo.height), photos.MAX_SIDE)
        self.assertEqual(len(Image.open(io.BytesIO(photo.content)).getexif()), 0)

    def test_not_a_photo(self):
        for data in (b"", b"<html>not an image</html>"):
            with self.subTest(data=data[:10]), self.assertRaises(ValidationError):
                photos.process_photo(data)


if __name__ == "__main__":
    unittest.main()
