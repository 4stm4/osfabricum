"""0053 — Add the calculator, image viewer and file manager to TinyDesk."""

from alembic import op
from sqlalchemy.orm import Session

from osfabricum.db.seed_data import seed_tinydesk_reference

revision = "0053"
down_revision = "0052"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with Session(bind=op.get_bind()) as session:
        seed_tinydesk_reference(session)
        session.commit()


def downgrade() -> None:
    # Keep installed package versions and group edits, as in the catalog seed.
    pass
