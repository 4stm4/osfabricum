"""0056 — Add TinyDesk desktop controls and network services."""

from alembic import op
from sqlalchemy.orm import Session

from osfabricum.db.seed_data import seed_tinydesk_reference

revision = "0056"
down_revision = "0055"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with Session(bind=op.get_bind()) as session:
        seed_tinydesk_reference(session)
        session.commit()


def downgrade() -> None:
    # Preserve already installed package versions and group edits.
    pass
