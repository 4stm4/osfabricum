"""0057 — Refresh TinyDesk controls for persistent Wi-Fi profiles."""

from alembic import op
from sqlalchemy import select, update

from osfabricum.db.models import Artifact, Package, PackageVersion

revision = "0057"
down_revision = "0056"
branch_labels = None
depends_on = None


def upgrade() -> None:
    old_controls = select(Artifact.id).where(
        Artifact.kind == "package",
        Artifact.name == "tinydesk-controls",
        Artifact.version.in_(("1.0.0", "1.0.1")),
    )
    op.get_bind().execute(
        update(PackageVersion)
        .where(
            PackageVersion.package_id.in_(
                select(Package.id).where(Package.name == "tinydesk-controls")
            ),
            PackageVersion.version == "latest",
            PackageVersion.artifact_id.in_(old_controls),
        )
        .values(artifact_id=None)
    )


def downgrade() -> None:
    # Existing builds may reference the newer package.
    pass
