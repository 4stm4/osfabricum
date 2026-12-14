"""0065 — Enable the Ocultum mini UART for a modem."""

from alembic import op
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from osfabricum.db.models import Kernel, KernelConfig

revision = "0065"
down_revision = "0064"
branch_labels = None
depends_on = None

_SERIAL_OPTIONS = (
    "CONFIG_SERIAL_8250_CONSOLE",
    "CONFIG_SERIAL_8250_EXTENDED",
    "CONFIG_SERIAL_8250_SHARE_IRQ",
    "CONFIG_SERIAL_8250_BCM2835AUX",
)


def _set_modem_uart(*, enabled: bool) -> None:
    with Session(bind=op.get_bind()) as session:
        kernel = session.scalar(
            select(Kernel).where(Kernel.name == "linux-ocultum-zero2w", Kernel.version == "6.18.67")
        )
        if kernel is None:
            return
        metadata = dict(kernel.metadata_json or {})
        previous = metadata.get("config", "")
        if not previous:
            return
        existing = previous.splitlines()
        overrides = tuple(
            prefix
            for option in _SERIAL_OPTIONS
            for prefix in (f"{option}=", f"# {option} is not set")
        )
        lines = [line for line in existing if not line.startswith(overrides)]
        console, extended, shared_irq, mini_uart = _SERIAL_OPTIONS
        if enabled:
            lines.extend((f"# {console} is not set", f"{extended}=y", f"{shared_irq}=y"))
        else:
            lines.append(f"{console}=y")
        lines.append(f"{mini_uart}=y")
        if sorted(lines) == sorted(existing):
            return
        metadata["config"] = "\n".join(lines) + "\n"
        kernel.metadata_json = metadata
        session.execute(
            update(KernelConfig)
            .where(KernelConfig.kernel_id == kernel.id)
            .values(config_artifact_id=None)
        )
        session.commit()


def upgrade() -> None:
    _set_modem_uart(enabled=True)


def downgrade() -> None:
    _set_modem_uart(enabled=False)
