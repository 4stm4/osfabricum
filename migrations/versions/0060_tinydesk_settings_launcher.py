"""0060 — Refresh TinyDesk controls with the relocated settings launcher."""

from alembic import op
from sqlalchemy import select, update

from osfabricum.db.models import Artifact, Package, PackageVersion

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None


def upgrade() -> None:
    previous_controls = select(Artifact.id).where(
        Artifact.kind == "package",
        Artifact.name == "tinydesk-controls",
        Artifact.version.in_(("1.0.0", "1.0.1", "1.0.2", "1.0.3")),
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
