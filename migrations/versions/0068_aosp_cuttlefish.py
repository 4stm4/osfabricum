"""0068 — Register AOSP for the x86_64 Cuttlefish target."""

from alembic import op
from sqlalchemy.orm import Session

from osfabricum.db.seed_data import seed_boards_from_yaml, seed_distribution_catalog

revision = "0068"
down_revision = "0067"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with Session(bind=op.get_bind()) as session:
        seed_boards_from_yaml(session)
        seed_distribution_catalog(session, distribution_name="aosp")
        session.commit()


def downgrade() -> None:
    # Preserve catalog references used by existing builds.
    pass
