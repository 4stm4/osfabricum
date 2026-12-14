"""0066 — Rebuild the Ocultum shell with the SIM800L dialer."""

from alembic import op
from sqlalchemy import select, update

from osfabricum.db.models import Artifact, Package, PackageVersion

revision = "0066"
down_revision = "0065"
branch_labels = None
depends_on = None


def upgrade() -> None:
    previous_shell = select(Artifact.id).where(
        Artifact.kind == "package",
        Artifact.name == "ocultum-shell",
        Artifact.version == "0.1.0",
    )
    op.get_bind().execute(
        update(PackageVersion)
        .where(
            PackageVersion.package_id.in_(
                select(Package.id).where(Package.name == "ocultum-shell")
            ),
            PackageVersion.version == "latest",
            PackageVersion.artifact_id.in_(previous_shell),
        )
        .values(artifact_id=None)
    )


def downgrade() -> None:
    # Existing builds can still reference the refreshed package.
    pass
