"""0067 — Keep Ocultum boot defaults in the catalog profile."""

from alembic import op
from sqlalchemy import select
from sqlalchemy.orm import Session

from osfabricum.db.models import Distribution, Profile

revision = "0067"
down_revision = "0066"
branch_labels = None
depends_on = None


def _set_profile_inputs(*, enabled: bool) -> None:
    with Session(bind=op.get_bind()) as session:
        profiles = session.scalars(
            select(Profile)
            .join(Distribution)
            .where(
                Distribution.name == "ocultum", Profile.name.in_(("minimal", "communicator", "dev"))
            )
        )
        for profile in profiles:
            inputs = dict(profile.inputs_json or {})
            boot: dict[str, str | int | None] = {"console": None, "vt_console": "tty3"}
            if profile.name == "minimal":
                boot["boot_size_mb"] = 32
            defaults = {"hostname": "ocultum", "image": boot}
            if enabled:
                profile.inputs_json = {**defaults, **inputs}
            else:
                profile.inputs_json = {
                    name: value
                    for name, value in inputs.items()
                    if name not in defaults or value != defaults[name]
                } or None
        session.commit()


def upgrade() -> None:
    _set_profile_inputs(enabled=True)


def downgrade() -> None:
    _set_profile_inputs(enabled=False)
