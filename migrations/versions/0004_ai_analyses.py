"""AI-аналізи (Gemini): збережений результат для авто або для всіх авто.

- scope: 'car' — аналіз одного авто (car_id), 'portfolio' — усіх авто разом;
- user_id: для 'portfolio' — чиї авто (бот — свої), порожнє — усі авто (адмінка);
- facts: цифри, пораховані backend-ом у SQL (на них спирається аналіз);
- result: перевірена відповідь моделі (висновок, категорії, ризики, поради);
- data_version: відбиток вхідних даних — щоб підказати, що операції змінилися після аналізу.

Видалили авто чи користувача — їхні аналізи видаляються автоматично (ON DELETE CASCADE).

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-01
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0004"
down_revision: Union[str, None] = "0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ai_analyses",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("scope", sa.String(10), nullable=False),
        sa.Column("car_id", sa.BigInteger(), sa.ForeignKey("cars.id", ondelete="CASCADE")),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE")),
        sa.Column("model", sa.String(64), nullable=False),
        sa.Column("facts", JSONB(), nullable=False),
        sa.Column("result", JSONB(), nullable=False),
        sa.Column("data_version", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("scope in ('car', 'portfolio')", name="ck_ai_analyses_scope"),
        sa.CheckConstraint(
            "(scope = 'car' and car_id is not null) or (scope = 'portfolio' and car_id is null)",
            name="ck_ai_analyses_scope_car",
        ),
    )
    op.create_index("ix_ai_analyses_car", "ai_analyses", ["car_id", sa.text("created_at DESC")])
    op.create_index(
        "ix_ai_analyses_portfolio", "ai_analyses", ["scope", "user_id", sa.text("created_at DESC")]
    )


def downgrade() -> None:
    op.drop_index("ix_ai_analyses_portfolio", table_name="ai_analyses")
    op.drop_index("ix_ai_analyses_car", table_name="ai_analyses")
    op.drop_table("ai_analyses")
