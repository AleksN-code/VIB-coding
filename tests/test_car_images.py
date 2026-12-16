"""Фото моделей з Вікіпедії (api/car_images.py): кеш і повтор після помилки. Без справжньої мережі."""

import io
import json
import unittest
import urllib.error
from unittest import mock

from api import car_images


def _wiki_answer(title: str) -> io.BytesIO:
    """Відповідь API Вікіпедії, як вона приходить з мережі."""
    page = {"title": title, "thumbnail": {"source": f"https://upload.wikimedia.org/{title}.jpg"}}
    return io.BytesIO(json.dumps({"query": {"pages": {"1": page}}}).encode())


class CarImagesTest(unittest.TestCase):
    def setUp(self):
        car_images._found.clear()
        car_images._failed_at.clear()

    def test_user_agent_has_contact(self):
        # Без контакту Вікіпедія відхиляє запити з хмарних серверів (DEBUG.md, розділ 24)
        self.assertIn("https://", car_images.HEADERS["User-Agent"])

    def test_found_image_is_cached(self):
        with mock.patch("urllib.request.urlopen", return_value=_wiki_answer("Audi Q7")) as urlopen:
            image = car_images.find_car_image("Audi", "Q7")
            again = car_images.find_car_image(" audi ", "q7 ")
        self.assertEqual(image.page_url, "https://en.wikipedia.org/wiki/Audi_Q7")
        self.assertEqual(again, image)
        self.assertEqual(urlopen.call_count, 1)  # другий раз — з кешу
        sent = urlopen.call_args.args[0]
        self.assertEqual(sent.get_header("User-agent"), car_images.HEADERS["User-Agent"])

    def test_other_article_is_ignored(self):
        with mock.patch("urllib.request.urlopen", return_value=_wiki_answer("Kei car")):
            self.assertIsNone(car_images.find_car_image("Test", "Car"))

    def test_error_is_retried_after_pause(self):
        error = urllib.error.HTTPError(car_images.SEARCH_URL, 403, "Forbidden", {}, None)
        with mock.patch("api.car_images.time.monotonic", return_value=1000.0), \
                mock.patch("urllib.request.urlopen", side_effect=error) as urlopen, \
                self.assertLogs("api.car_images", "WARNING") as logs:
            self.assertIsNone(car_images.find_car_image("Ford", "Kuga"))
            self.assertIsNone(car_images.find_car_image("Ford", "Kuga"))
        self.assertEqual(urlopen.call_count, 1)  # одразу не повторюємо
        self.assertIn("HTTP 403", logs.output[0])

        later = 1000.0 + car_images.RETRY_SECONDS + 1
        with mock.patch("api.car_images.time.monotonic", return_value=later), \
                mock.patch("urllib.request.urlopen", return_value=_wiki_answer("Ford Kuga")):
            self.assertIsNotNone(car_images.find_car_image("Ford", "Kuga"))  # через 10 хв — знову шукаємо


if __name__ == "__main__":
    unittest.main()
