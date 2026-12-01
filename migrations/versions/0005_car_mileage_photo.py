"""Пробіг авто й головне фото авто.

- cars.mileage: пробіг у км (необов'язковий, 0 … 2 000 000);
- car_photos: одне головне фото авто, стиснуте JPEG. Окрема таблиця, щоб звичайні
  запити до cars не тягнули з бази сотні кілобайт картинок.
  Видалили авто — його фото видаляється (ON DELETE CASCADE).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-01
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: Union[str, None] = "0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("cars", sa.Column("mileage", sa.Integer()))
    op.create_check_constraint(
        "ck_cars_mileage_range", "cars", "mileage is null or mileage between 0 and 2000000"
    )

    op.create_table(
        "car_photos",
        sa.Column(
            "car_id", sa.BigInteger(), sa.ForeignKey("cars.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column("content_type", sa.String(32), nullable=False),
        sa.Column("width", sa.Integer(), nullable=False),
        sa.Column("height", sa.Integer(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("car_photos")
    op.drop_constraint("ck_cars_mileage_range", "cars", type_="check")
    op.drop_column("cars", "mileage")
