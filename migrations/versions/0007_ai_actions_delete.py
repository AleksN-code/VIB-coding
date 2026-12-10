"""Дії AI: ще один тип — delete_transaction (видалити витрату за підтвердженням людини).

AI лише пропонує видалити одну витрату; видаляє backend після кнопки «Видалити».
Повні дані видаленої операції лишаються в журналі ai_actions (колонка previous) —
видно, що саме й коли видалено, і за потреби операцію можна відновити вручну.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-10
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0007"
down_revision: Union[str, None] = "0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_constraint("ck_ai_actions_type", "ai_actions", type_="check")
    op.create_check_constraint(
        "ck_ai_actions_type",
        "ai_actions",
        "action_type in ('create_expense', 'update_transaction', 'delete_transaction')",
    )


def downgrade() -> None:
    # Записи журналу про видалення лишаються лише в новій схемі — прибираємо їх перед поверненням обмеження
    op.execute("delete from ai_actions where action_type = 'delete_transaction'")
    op.drop_constraint("ck_ai_actions_type", "ai_actions", type_="check")
    op.create_check_constraint(
        "ck_ai_actions_type", "ai_actions", "action_type in ('create_expense', 'update_transaction')"
    )
