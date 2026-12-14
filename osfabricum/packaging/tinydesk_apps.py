"""Build and package the selected ARM64 applications for TinyDesk."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from osfabricum.packaging.builder import build_ofpkg
from osfabricum.packaging.registry import register
from osfabricum.store.ingest import ingest_blob

_DEBIAN_LIBRARY_DIR = "usr/lib/aarch64-linux-gnu"
_DILLO_VERSION = "3.3.0"
_DILLO_SOURCE = (
    f"https://deb.debian.org/debian/pool/main/d/dillo/dillo_{_DILLO_VERSION}.orig.tar.gz"
)
_DILLO_SHA256 = "db1863261d5efbd27b090e430c88064082b891cea1edf7a14e234cca51754f60"
_CA_BUNDLE = "etc/ssl/certs/ca-certificates.crt"
_DILLO_BUILD_DEPS = (
    "g++",
    "make",
    "pkg-config",
    "libfltk1.3-dev",
    "libssl-dev",
    "libjpeg-dev",
    "libpng-dev",
    "zlib1g-dev",
    "libx11-dev",
)
_APPLICATION_FILES: dict[str, dict[str, tuple[str, ...]]] = {
    "xcalc": {
        "x11-apps": (
            "usr/bin/xcalc",
            "etc/X11/app-defaults/XCalc",
            "etc/X11/app-defaults/XCalc-color",
        ),
        "xbitmaps": ("usr/include/X11/bitmaps",),
    },
    "xli": {
        "xli": ("usr/bin/xli",),
        "libjpeg62-turbo": (f"{_DEBIAN_LIBRARY_DIR}/libjpeg.so.62",),
    },
    "nnn": {
        "nnn": ("usr/bin/nnn",),
        "libncursesw6": (f"{_DEBIAN_LIBRARY_DIR}/libncursesw.so.6",),
        "libreadline8t64": (f"{_DEBIAN_LIBRARY_DIR}/libreadline.so.8",),
        "libtinfo6": (),  # Holds the ncurses copyright notice.
        "ncurses-base": (
            "usr/share/terminfo/x/xterm",
            "usr/share/terminfo/x/xterm-256color",
            "usr/share/terminfo/l/linux",
            "usr/share/terminfo/v/vt100",
        ),
    },
    "dillo": {
        "ca-certificates": (),
        "libfltk1.3t64": (f"{_DEBIAN_LIBRARY_DIR}/libfltk.so.1.3",),
        "libgcc-s1": (f"{_DEBIAN_LIBRARY_DIR}/libgcc_s.so.1",),
        "libssl3t64": (
            f"{_DEBIAN_LIBRARY_DIR}/libcrypto.so.3",
            f"{_DEBIAN_LIBRARY_DIR}/libssl.so.3",
        ),
        "libstdc++6": (f"{_DEBIAN_LIBRARY_DIR}/libstdc++.so.6",),
        "libzstd1": (f"{_DEBIAN_LIBRARY_DIR}/libzstd.so.1",),
    },
}

_IMAGE_VIEWER = r"""#!/bin/sh
while printf 'PNG or JPEG file (Enter to cancel): ' && IFS= read -r image; do
    [ -n "$image" ] || exit 0
    case "$image" in
        /*) ;;
        *) image="$PWD/$image" ;;
    esac
    if [ -f "$image" ] && [ -r "$image" ]; then
        exec /usr/bin/xli "$image"
    fi
    printf 'Cannot read %s\n' "$image"
done
"""


@dataclass
class TinyDeskAppBuildResult:
    success: bool
    artifact_id: str | None = None
    error: str | None = None
    logs: list[str] = field(default_factory=list)


def _stage_dillo(work: Path, destdir: Path, jobs: int, logs: list[str]) -> None:
    """Build the pinned release and stage its system certificate bundle."""
    ca_dir = work / "ca-certificates/usr/share/ca-certificates/mozilla"
    roots = sorted(ca_dir.glob("*.crt"))
    if not roots:
        raise ValueError("Debian ca-certificates contains no Mozilla root certificates")
    bundle = destdir / _CA_BUNDLE
    bundle.parent.mkdir(parents=True, exist_ok=True)
    bundle.write_bytes(b"\n".join(root.read_bytes().rstrip() for root in roots) + b"\n")

    logs.append(f"[dillo] building {_DILLO_VERSION} with {len(roots)} trusted root certificates")
    subprocess.run(
        ["apt-get", "install", "-y", "-qq", "--no-install-recommends", *_DILLO_BUILD_DEPS],
        check=True,
        capture_output=True,
        text=True,
        timeout=300,
        env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"},
    )
    source_archive = work / "dillo-source.tar.gz"
    with urllib.request.urlopen(_DILLO_SOURCE, timeout=60) as response:
        source = response.read()
    if hashlib.sha256(source).hexdigest() != _DILLO_SHA256:
        raise ValueError(f"Dillo {_DILLO_VERSION} source checksum mismatch")
    source_archive.write_bytes(source)
    with tarfile.open(source_archive, "r:gz") as archive:
        archive.extractall(work, filter="data")

    src_dir = work / f"dillo-{_DILLO_VERSION}"
    configure = subprocess.run(
        [
            "./configure",
            "--prefix=/usr",
            "--sysconfdir=/etc",
            f"--with-ca-certs-file=/{_CA_BUNDLE}",
            "--disable-brotli",
            "--disable-webp",
        ],
        cwd=src_dir,
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if "Using OpenSSL as TLS library" not in configure.stdout:
        raise ValueError("Dillo configure did not enable OpenSSL")
    for command in (
        ["make", f"-j{jobs}"],
        ["make", "install-strip", f"DESTDIR={destdir}"],
    ):
        subprocess.run(
            command,
            cwd=src_dir,
            check=True,
            capture_output=True,
            text=True,
            timeout=600,
        )


def _build_application(
    name: str,
    *,
    arch: str,
    store_root: Path,
    db_url: str | None = None,
    jobs: int = 4,
) -> TinyDeskAppBuildResult:
    """Stage the application and only its selected runtime dependencies."""
    if arch != "aarch64":
        return TinyDeskAppBuildResult(False, error=f"{name} is only packaged for aarch64")

    logs: list[str] = []
    packages = _APPLICATION_FILES[name]
    with tempfile.TemporaryDirectory(prefix=f"osfab-{name}-") as tmp:
        work = Path(tmp)
        destdir = work / "stage"
        try:
            native_arch = subprocess.check_output(["dpkg", "--print-architecture"], text=True)
            if native_arch.strip() != "arm64":
                return TinyDeskAppBuildResult(False, error=f"{name} needs an ARM64 Debian worker")
            subprocess.run(
                ["apt-get", "update", "-qq"],
                check=True,
                capture_output=True,
                text=True,
                timeout=180,
            )
            subprocess.run(
                ["apt-get", "download", *packages],
                cwd=work,
                check=True,
                capture_output=True,
                text=True,
                timeout=180,
            )
            inputs = hashlib.sha256()
            archives: dict[str, Path] = {}
            for package, paths in packages.items():
                (archive,) = work.glob(f"{package}_*.deb")
                archives[package] = archive
                inputs.update(hashlib.sha256(archive.read_bytes()).digest())
                extracted = work / package
                subprocess.run(
                    ["dpkg-deb", "-x", archive, extracted],
                    check=True,
                    capture_output=True,
                    text=True,
                )

                copyright_path = f"usr/share/doc/{package}/copyright"
                for relative in (*paths, copyright_path):
                    source = extracted / relative
                    if relative == copyright_path and not source.is_file():
                        continue
                    target = destdir / relative
                    if source.is_dir():
                        shutil.copytree(source, target)
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(source, target)
                logs.append(f"[{name}] staged runtime files from {archive.name}")

            if name == "xli":
                launcher = destdir / "usr/bin/tinydesk-view-image"
                launcher.write_text(_IMAGE_VIEWER, encoding="utf-8")
                launcher.chmod(0o755)
                inputs.update(_IMAGE_VIEWER.encode())

            if name == "dillo":
                _stage_dillo(work, destdir, jobs, logs)
                version = _DILLO_VERSION
                build_system = "autotools"
                inputs.update(bytes.fromhex(_DILLO_SHA256))
            else:
                version = subprocess.check_output(
                    ["dpkg-deb", "-f", archives[next(iter(packages))], "Version"],
                    text=True,
                    stderr=subprocess.PIPE,
                ).strip()
                build_system = "debian-binary"
            package_path = build_ofpkg(
                name=name,
                version=version,
                arch=arch,
                destdir=destdir,
                output_dir=work,
                build_system=build_system,
                source_hash=inputs.hexdigest(),
            )
            artifact = ingest_blob(
                data=package_path.read_bytes(),
                store_root=store_root,
                store_key=f"packages/{name}/{version}/{arch}/{package_path.name}",
                kind="package",
                name=name,
                version=version,
                arch=arch,
                media_type="application/zip",
                db_url=db_url,
                retention_class="permanent",
                input_hash=inputs.hexdigest(),
            )
            logs.append(f"[{name}] packaged {artifact.size_bytes} bytes")
            return TinyDeskAppBuildResult(True, artifact_id=artifact.id, logs=logs)
        except subprocess.CalledProcessError as exc:
            output = (exc.stderr or exc.stdout or "").strip()
            error = f"{exc.cmd[0]} exited with {exc.returncode}\n{output[-4000:]}"
            return TinyDeskAppBuildResult(False, error=error, logs=logs)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            return TinyDeskAppBuildResult(False, error=str(exc), logs=logs)


for _name in _APPLICATION_FILES:
    register(_name)(partial(_build_application, _name))
