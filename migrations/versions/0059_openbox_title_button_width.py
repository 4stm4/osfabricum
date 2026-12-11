"""0059 — Refresh Openbox packages to support wider title-bar buttons."""

from alembic import op
from sqlalchemy import or_, select, update

from osfabricum.db.models import Artifact, Package, PackageVersion

revision = "0059"
down_revision = "0058"
branch_labels = None
depends_on = None


def upgrade() -> None:
    previous_openbox = select(Artifact.id).where(
        Artifact.kind == "package",
        Artifact.name == "openbox",
        or_(
            Artifact.store_key.like("packages/openbox/3.6.1/%/openbox.ofpkg"),
            Artifact.store_key.like("packages/openbox/3.6.1-v2/%/openbox.ofpkg"),
        ),
    )
    op.get_bind().execute(
        update(PackageVersion)
        .where(
            PackageVersion.package_id.in_(
                select(Package.id).where(Package.name == "openbox")
            ),
            PackageVersion.version == "latest",
            PackageVersion.artifact_id.in_(previous_openbox),
        )
        .values(artifact_id=None)
    )


def downgrade() -> None:
    # Existing builds may reference the refreshed package.
    pass
