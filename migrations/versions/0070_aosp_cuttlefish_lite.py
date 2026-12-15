"""0070 — Register the lightweight ARM64 Cuttlefish profile."""

from alembic import op
from sqlalchemy.orm import Session

from osfabricum.db.seed_data import seed_distribution_catalog

revision = "0070"
down_revision = "0069"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with Session(bind=op.get_bind()) as session:
        seed_distribution_catalog(session, distribution_name="aosp")
        session.commit()


def downgrade() -> None:
    # Preserve catalog references used by existing builds.
    pass
