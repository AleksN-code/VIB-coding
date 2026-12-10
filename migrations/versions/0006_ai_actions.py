"""Дії, запропоновані AI-чатом (pending actions), — і журнал цих дій (audit log).

AI сам у фінансові таблиці не пише: tool чату лише створює тут чернетку зі статусом
'pending'. Операцію записує backend, коли людина натисне «Підтвердити».

- action_type: 'create_expense' (нова витрата) або 'update_transaction' (зміна витрати);
- payload: дані дії — рівно ті поля, які отримає спільна логіка (app/services.py);
- previous: як операція виглядала до зміни (для 'update_transaction') — щоб показати
  «було → стане» і не застосувати зміну, якщо операцію тим часом змінили;
- status: pending → confirmed / cancelled / failed / expired;
- source + user_id: хто — адмінка ('web', user_id порожнє) чи користувач бота ('bot');
- transaction_id: яку операцію змінюємо, а після підтвердження — яку створено;
- result / error: чим закінчилось — для людини, без секретів.

Зовнішніх ключів на авто й операції немає навмисно: журнал має пережити видалення авто чи операції.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-10
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0006"
down_revision: Union[str, None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ai_actions",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("thread_id", sa.String(64), nullable=False),
        sa.Column("action_type", sa.String(32), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("previous", JSONB()),
        sa.Column("status", sa.String(12), server_default="pending", nullable=False),
        sa.Column("source", sa.String(8), nullable=False),
        sa.Column("user_id", sa.BigInteger()),
        sa.Column("car_id", sa.BigInteger()),
        sa.Column("transaction_id", sa.BigInteger()),
        sa.Column("warning", sa.Text()),
        sa.Column("result", sa.Text()),
        sa.Column("error", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "action_type in ('create_expense', 'update_transaction')", name="ck_ai_actions_type"
        ),
        sa.CheckConstraint(
            "status in ('pending', 'confirmed', 'cancelled', 'failed', 'expired')", name="ck_ai_actions_status"
        ),
        sa.CheckConstraint("source in ('web', 'bot')", name="ck_ai_actions_source"),
    )
    op.create_index("ix_ai_actions_thread_status", "ai_actions", ["thread_id", "status"])
    op.create_index("ix_ai_actions_created", "ai_actions", [sa.text("created_at DESC")])


def downgrade() -> None:
    op.drop_index("ix_ai_actions_created", table_name="ai_actions")
    op.drop_index("ix_ai_actions_thread_status", table_name="ai_actions")
    op.drop_table("ai_actions")
