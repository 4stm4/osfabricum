"""Package the native Ocultum framebuffer shell and its BusyBox startup script."""

from __future__ import annotations

import hashlib
import platform
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from osfabricum.packaging.builder import build_ofpkg
from osfabricum.packaging.registry import register
from osfabricum.store.ingest import ingest_blob

_NAME = "ocultum-shell"
_VERSION = "0.2.0"
_SOURCE = Path(__file__).resolve().parents[2] / "catalog" / "ocultum"


@dataclass
class OcultumShellBuildResult:
    success: bool
    artifact_id: str | None = None
    error: str | None = None
    logs: list[str] = field(default_factory=list)


@register(_NAME)
def build_ocultum_shell(
    *,
    arch: str,
    store_root: Path,
    db_url: str | None = None,
    jobs: int = 1,
) -> OcultumShellBuildResult:
    if arch != "aarch64" or platform.system() != "Linux" or platform.machine() != "aarch64":
        return OcultumShellBuildResult(False, error="ocultum-shell requires an ARM64 Linux worker")

    with tempfile.TemporaryDirectory(prefix="osfab-ocultum-shell-") as temp:
        work = Path(temp)
        stage = work / "stage"
        binary = stage / "usr" / "bin" / _NAME
        service = stage / "etc" / "init.d" / "S50ocultum-shell"
        sources = [_SOURCE / "shell.c", _SOURCE / "modem.c"]
        binary.parent.mkdir(parents=True)
        service.parent.mkdir(parents=True)
        try:
            subprocess.run(
                [
                    "gcc",
                    "-std=c11",
                    "-Os",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-static",
                    "-s",
                    "-ffunction-sections",
                    "-fdata-sections",
                    "-Wl,--gc-sections",
                    *(str(source) for source in sources),
                    "-o",
                    str(binary),
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=90,
            )
            shutil.copyfile(_SOURCE / service.name, service)
            service.chmod(0o755)
            inputs = [*sources, _SOURCE / "modem.h", service]
            source_hash = hashlib.sha256(b"".join(path.read_bytes() for path in inputs)).hexdigest()
            package = build_ofpkg(
                name=_NAME,
                version=_VERSION,
                arch=arch,
                destdir=stage,
                output_dir=work,
                description="Ocultum framebuffer shell",
                build_system="gcc",
                source_hash=source_hash,
            )
            artifact = ingest_blob(
                data=package.read_bytes(),
                store_root=store_root,
                store_key=f"packages/{_NAME}/{_VERSION}/{arch}/{source_hash}/{package.name}",
                kind="package",
                name=_NAME,
                version=_VERSION,
                arch=arch,
                media_type="application/zip",
                db_url=db_url,
                retention_class="permanent",
            )
            return OcultumShellBuildResult(
                True,
                artifact_id=artifact.id,
                logs=[f"[{_NAME}] binary: {binary.stat().st_size} bytes"],
            )
        except subprocess.CalledProcessError as exc:
            return OcultumShellBuildResult(False, error=(exc.stderr or str(exc)).strip())
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            return OcultumShellBuildResult(False, error=str(exc))
