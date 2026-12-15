"""0071 — Register the ARM64 Cuttlefish Lite repack profile."""

from alembic import op
from sqlalchemy.orm import Session

from osfabricum.db.seed_data import seed_distribution_catalog

revision = "0071"
down_revision = "0070"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with Session(bind=op.get_bind()) as session:
        seed_distribution_catalog(session, distribution_name="aosp")
        session.commit()


def downgrade() -> None:
    # Preserve catalog references used by existing builds.
    pass
