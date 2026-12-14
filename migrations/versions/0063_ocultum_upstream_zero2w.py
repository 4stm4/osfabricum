"""0063 — Use upstream Linux and a BusyBox baseline for Ocultum."""

from pathlib import Path

import yaml
from alembic import op
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from osfabricum.db.models import (
    Board,
    Distribution,
    PackageGroup,
    PackageSet,
    PackageSetMember,
    Profile,
)
from osfabricum.db.seed_data import (
    seed_distribution_catalog,
    seed_kernels_from_yaml,
    seed_ocultum_reference,
)
from osfabricum.firmware.fetch import register_firmware

revision = "0063"
down_revision = "0062"
branch_labels = None
depends_on = None


def _remove_minimal_groups(session: Session, names: tuple[str, ...]) -> None:
    dist_id = select(Distribution.id).where(Distribution.name == "ocultum").scalar_subquery()
    set_id = (
        select(PackageSet.id)
        .where(PackageSet.distribution_id == dist_id, PackageSet.name == "ocultum-minimal")
        .scalar_subquery()
    )
    groups = select(PackageGroup.id).where(
        PackageGroup.distribution_id == dist_id, PackageGroup.name.in_(names)
    )
    session.execute(
        delete(PackageSetMember).where(
            PackageSetMember.set_id == set_id, PackageSetMember.group_id.in_(groups)
        )
    )


def upgrade() -> None:
    firmware_path = Path(__file__).parents[2] / "catalog" / "seed" / "firmware.yaml"
    entries = yaml.safe_load(firmware_path.read_text())["items"]
    with Session(bind=op.get_bind()) as session:
        seed_kernels_from_yaml(session)
        register_firmware(session, [item for item in entries if item["board"] == "rpi-zero-2w"])
        seed_distribution_catalog(session, distribution_name="ocultum")
        _remove_minimal_groups(session, ("ocultum-base", "ocultum-ui"))
        session.commit()


def downgrade() -> None:
    with Session(bind=op.get_bind()) as session:
        seed_ocultum_reference(session)
        _remove_minimal_groups(session, ("ocultum-core",))
        previous_board = session.scalar(select(Board.id).where(Board.name == "qemu-x86_64"))
        dist_id = session.scalar(select(Distribution.id).where(Distribution.name == "ocultum"))
        profiles = session.scalars(
            select(Profile).where(
                Profile.distribution_id == dist_id,
                Profile.name.in_(("minimal", "communicator", "dev")),
            )
        )
        for profile in profiles:
            inputs = dict(profile.inputs_json or {})
            inputs.pop("lock_board", None)
            profile.inputs_json = inputs or None
            profile.board_id = previous_board
            profile.kernel_id = None
        session.commit()
