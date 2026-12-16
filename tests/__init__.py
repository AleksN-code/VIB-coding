"""Автотести проєкту: python -m unittest discover -s tests -t .

Працюють без бази, без інтернету й без секретів — однаково на ПК і в GitHub Actions.
Запускаються в межах preflight (scripts/preflight.py).
"""

import logging

# Логи коду під час тестів лише засмічують звіт: що важливо, тест перевіряє сам (assertLogs).
# Root уже має обробник — тож logging.basicConfig в api/main.py свій не додасть.
logging.basicConfig(level=logging.CRITICAL, handlers=[logging.NullHandler()])
