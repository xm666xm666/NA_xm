"""grant the Excel preview permission to existing non-superadmin users.

Revision ID: 20261215_01
Revises: 20261013_03
"""

import json

from alembic import op
import sqlalchemy as sa


revision = "20261215_01"
down_revision = "20261013_03"
branch_labels = None
depends_on = None

VALID_FEATURES = {
    "workspace",
    "extraction",
    "batch",
    "platform",
    "data_summary",
    "upstream",
    "upstream_create",
    "upstream_bill",
    "overview",
    "excel_preview",
    "agent",
}
DEFAULT_FEATURES = {"extraction", "excel_preview"}


def upgrade() -> None:
    connection = op.get_bind()
    users = sa.table(
        "web_users",
        sa.column("id", sa.Integer()),
        sa.column("role", sa.String()),
        sa.column("features_json", sa.Text()),
    )
    rows = connection.execute(sa.select(users.c.id, users.c.role, users.c.features_json)).mappings()
    for row in rows:
        role = str(row["role"] or "user")
        if role == "superadmin":
            continue
        try:
            values = json.loads(row["features_json"] or "[]")
        except (TypeError, ValueError):
            values = []
        if not isinstance(values, list):
            values = []
        features = {str(value) for value in values if str(value) in VALID_FEATURES}
        if not features:
            features = set(DEFAULT_FEATURES)
        features.add("excel_preview")
        role = "admin" if features - DEFAULT_FEATURES else "user"
        connection.execute(
            users.update()
            .where(users.c.id == row["id"])
            .values(role=role, features_json=json.dumps(sorted(features), ensure_ascii=False))
        )


def downgrade() -> None:
    # Removing a default grant from already-provisioned accounts is not safe:
    # it may leave a previously admin/user account without its configured set.
    pass