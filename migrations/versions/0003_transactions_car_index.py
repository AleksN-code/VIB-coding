"""Індекс для операцій авто: фільтр і сторінки рахуються в SQL.

Адмінка й бот показують операції одного авто, нові зверху, сторінками:
    WHERE car_id = :car_id [AND тип] ORDER BY operation_date DESC, id DESC LIMIT … OFFSET …
Індекс (car_id, operation_date DESC, id DESC) дозволяє базі одразу знайти операції
потрібного авто вже в потрібному порядку, а не переглядати всю таблицю.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-01
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: Union[str, None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "ix_transactions_car_date",
        "transactions",
        ["car_id", sa.text("operation_date DESC"), sa.text("id DESC")],
    )


def downgrade() -> None:
    op.drop_index("ix_transactions_car_date", table_name="transactions")
