"""0055 — Rebuild the cached TinyDesk browser with current TLS support."""

from alembic import op
from sqlalchemy import select, update

from osfabricum.db.models import Artifact, Package, PackageVersion

revision = "0055"
down_revision = "0054"
branch_labels = None
depends_on = None


def upgrade() -> None:
    legacy_dillo = select(Artifact.id).where(
        Artifact.kind == "package",
        Artifact.name == "dillo",
        Artifact.store_key.like("packages/dillo/3.0.5%/aarch64/dillo-3.0.5%-aarch64.ofpkg"),
    )
    op.get_bind().execute(
        update(PackageVersion)
        .where(
            PackageVersion.package_id.in_(select(Package.id).where(Package.name == "dillo")),
            PackageVersion.version == "latest",
            PackageVersion.artifact_id.in_(legacy_dillo),
        )
        .values(artifact_id=None)
    )


def downgrade() -> None:
    # Later builds may already reference the new artifact.
    pass
