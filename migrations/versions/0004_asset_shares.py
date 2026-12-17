"""Owner-managed public media links."""

from alembic import op
from app.db import AssetShareRow

revision = "0004_asset_shares"
down_revision = "0003_accounts_instances"
branch_labels = None
depends_on = None


def upgrade():
    AssetShareRow.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    AssetShareRow.__table__.drop(op.get_bind(), checkfirst=True)
