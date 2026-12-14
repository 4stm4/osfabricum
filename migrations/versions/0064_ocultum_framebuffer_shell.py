"""0064 — Add the Ocultum framebuffer shell and VirtIO support."""

from alembic import op
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from osfabricum.db.models import (
    Distribution,
    Kernel,
    KernelConfig,
    Package,
    PackageGroup,
    PackageGroupMember,
)
from osfabricum.db.seed_data import seed_distribution_catalog

revision = "0064"
down_revision = "0063"
branch_labels = None
depends_on = None

_OPTIONS = (
    "CONFIG_DRM_VIRTIO_GPU=y",
    "CONFIG_FB_DEVICE=y",
    "CONFIG_INPUT_EVDEV=y",
    "CONFIG_VIRTIO_MMIO=y",
    "CONFIG_VIRTIO_INPUT=y",
)


def _update_kernel(session: Session, *, enable: bool) -> None:
    kernel = session.scalar(
        select(Kernel).where(Kernel.name == "linux-ocultum-zero2w", Kernel.version == "6.18.67")
    )
    if kernel is None:
        return
    metadata = dict(kernel.metadata_json or {})
    previous = metadata["config"]
    lines = previous.splitlines()
    if enable:
        lines.extend(option for option in _OPTIONS if option not in lines)
    else:
        lines = [line for line in lines if line not in _OPTIONS]
    config = "\n".join(lines) + "\n"
    if config == previous:
        return
    metadata["config"] = config
    kernel.metadata_json = metadata
    session.execute(
        update(KernelConfig)
        .where(KernelConfig.kernel_id == kernel.id)
        .values(config_artifact_id=None)
    )


def upgrade() -> None:
    with Session(bind=op.get_bind()) as session:
        seed_distribution_catalog(session, distribution_name="ocultum")
        _update_kernel(session, enable=True)
        session.commit()


def downgrade() -> None:
    with Session(bind=op.get_bind()) as session:
        group_id = (
            select(PackageGroup.id)
            .join(Distribution, Distribution.id == PackageGroup.distribution_id)
            .where(Distribution.name == "ocultum", PackageGroup.name == "ocultum-core")
            .scalar_subquery()
        )
        package_id = select(Package.id).where(Package.name == "ocultum-shell").scalar_subquery()
        session.execute(
            delete(PackageGroupMember).where(
                PackageGroupMember.group_id == group_id, PackageGroupMember.package_id == package_id
            )
        )
        _update_kernel(session, enable=False)
        session.commit()
