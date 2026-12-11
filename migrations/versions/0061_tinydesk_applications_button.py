"""0061 — Refresh TinyDesk controls with an Applications button."""

from alembic import op
from sqlalchemy import select, update

from osfabricum.db.models import Artifact, Package, PackageVersion

revision = "0061"
down_revision = "0060"
branch_labels = None
depends_on = None


def upgrade() -> None:
    previous_controls = select(Artifact.id).where(
        Artifact.kind == "package",
        Artifact.name == "tinydesk-controls",
        Artifact.version == "1.0.4",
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
    # Builds can retain references to the refreshed package.
    pass
