"""0058 — Refresh TinyDesk controls with a resizable settings window."""

from alembic import op
from sqlalchemy import select, update

from osfabricum.db.models import Artifact, Package, PackageVersion

revision = "0058"
down_revision = "0057"
branch_labels = None
depends_on = None


def upgrade() -> None:
    previous_controls = select(Artifact.id).where(
        Artifact.kind == "package",
        Artifact.name == "tinydesk-controls",
        Artifact.version == "1.0.2",
    )
    op.get_bind().execute(
        update(PackageVersion)
        .where(
            PackageVersion.package_id.in_(
                select(Package.id).where(Package.name == "tinydesk-controls")
            ),
            PackageVersion.version == "latest",
            PackageVersion.artifact_id.in_(previous_controls),
        )
        .values(artifact_id=None)
    )


def downgrade() -> None:
    # Existing builds may reference the refreshed package.
    pass
