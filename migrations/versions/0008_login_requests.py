"""Вхід на сайт через Telegram-бота: таблиця login_requests.

Сайт не може сам дізнатися, хто людина в Telegram, тому вхід іде через нашого бота:
1. сайт створює запит і відкриває посилання t.me/<бот>?start=login_<секрет>;
2. бот показує код перевірки (той самий, що на сайті) і кнопку «Підтвердити вхід»;
3. сайт отримує сесію — лише той браузер, що створив запит (у нього свій секрет у cookie).

- token_hash, browser_hash — SHA-256 секретів, самих секретів у базі немає;
- check_code — код перевірки, щоб людина не підтвердила чужий вхід (чуже посилання);
- status: pending → confirmed / rejected; confirmed → used (сесію видано, повторно — ні);
- user_id — хто відкрив посилання в боті; видалили користувача — видаляються і його запити;
- expires_at — запит діє кілька хвилин.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-10
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: Union[str, None] = "0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "login_requests",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("browser_hash", sa.String(64), nullable=False),
        sa.Column("check_code", sa.String(8), nullable=False),
        sa.Column("status", sa.String(12), server_default="pending", nullable=False),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE")),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "status in ('pending', 'confirmed', 'rejected', 'used')", name="ck_login_requests_status"
        ),
        sa.UniqueConstraint("token_hash", name="uq_login_requests_token_hash"),
    )


def downgrade() -> None:
    op.drop_table("login_requests")
