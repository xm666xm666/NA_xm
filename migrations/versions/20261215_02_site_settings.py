"""add the site-level settings table for session idle timeout.

Revision ID: 20261215_02
Revises: 20261215_01
"""

from alembic import op
import sqlalchemy as sa


revision = "20261215_02"
down_revision = "20261215_01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "web_site_settings" not in inspector.get_table_names():
        op.create_table(
            "web_site_settings",
            sa.Column("key", sa.String(length=64), nullable=False),
            sa.Column("value", sa.Text(), nullable=False, server_default=""),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.PrimaryKeyConstraint("key"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "web_site_settings" in inspector.get_table_names():
        op.drop_table("web_site_settings")
