"""Build the TinyDesk panel, settings and network services on ARM64 Debian."""

from __future__ import annotations

import datetime
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from osfabricum.packaging.builder import build_ofpkg
from osfabricum.packaging.registry import register
from osfabricum.packaging.tinydesk_apps import TinyDeskAppBuildResult
from osfabricum.store.ingest import ingest_blob

_ROOT = Path(__file__).resolve().parents[2]
_CATALOG = _ROOT / "catalog/tinydesk"
_APT = (
    "alsa-utils",
    "bluez",
    "cargo",
    "dbus-daemon",
    "dbus-bin",
    "g++",
    "iproute2",
    "kmod",
    "libfltk1.3-dev",
    "libinput-bin",
    "tint2",
    "udev",
    "wpasupplicant",
    "wireless-regdb",
    "xdotool",
)
_PROGRAMS = (
    "/usr/bin/tint2",
    "/usr/sbin/wpa_supplicant",
    "/usr/sbin/ip",
    "/usr/sbin/modprobe",
    "/usr/bin/dbus-daemon",
    "/usr/bin/dbus-uuidgen",
    "/usr/bin/bluetoothctl",
    "/usr/libexec/bluetooth/bluetoothd",
    "/usr/bin/amixer",
    "/usr/bin/aplay",
    "/usr/bin/arecord",
    "/usr/bin/udevadm",
    "/usr/lib/systemd/systemd-udevd",
    "/usr/bin/xdotool",
)
_DATA = (
    "/usr/share/alsa",
    "/usr/share/libinput",
    "/usr/lib/udev/rules.d/60-input-id.rules",
    "/usr/lib/udev/rules.d/60-persistent-input.rules",
    "/usr/share/dbus-1/system.conf",
    "/usr/share/dbus-1/system.d",
    "/usr/share/dbus-1/system-services",
)
_CONTROL_FILES = {
    "tint2rc": "etc/tint2/tint2rc",
    "init-controls.sh": "etc/init.d/S35tinydesk-controls",
    "nanodns.conf": "etc/tinydesk/nanodns.conf",
    "wpa.conf": "etc/tinydesk/wpa.conf",
    "settings.desktop": "usr/share/applications/tinydesk-settings.desktop",
    "settings.xpm": "usr/share/pixmaps/tinydesk-settings.xpm",
}
# Pin the Raspberry Pi downstream firmware trees. Only ship Zero 2 W blobs.
_WIFI = "RPi-Distro/firmware-nonfree/323b1ec66b69c7b8f0f5cfa47e282d085b2e129e"
_BT = "RPi-Distro/bluez-firmware/924fde7d1f0613d796e4512ac44ac33e4b91c4e3"
_ZERO = "raspberrypi,model-zero-2-w"
_WIFI_FILES = {
    "brcmfmac43436-sdio": (".bin", ".clm_blob", ".txt"),
    "brcmfmac43436s-sdio": (".bin", ".txt"),
}
_WIFI_ALIASES = {
    "brcmfmac43436-sdio": ("brcmfmac43430b0-sdio", "brcmfmac43436-sdio"),
    "brcmfmac43436s-sdio": ("brcmfmac43430-sdio", "brcmfmac43436s-sdio"),
}


def _copy(source: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        shutil.copytree(source, dest, dirs_exist_ok=True)
    else:
        shutil.copy2(source.resolve(strict=True), dest)


def _stage_runtime(executables: list[Path], stage: Path) -> None:
    for executable in executables:
        if executable.is_relative_to(stage):
            source = executable
        else:
            source = executable.resolve(strict=True)
            _copy(source, stage / executable.relative_to("/"))
        dependencies = subprocess.check_output(["ldd", source], text=True, stderr=subprocess.STDOUT)
        if "not found" in dependencies:
            raise ValueError(f"missing runtime library for {executable}:\n{dependencies}")
        for path in re.findall(r"(?:=> |^\s*)(/\S+)\s+\(", dependencies, flags=re.MULTILINE):
            library = Path(path)
            _copy(library, stage / Path(path).relative_to("/"))


def _download(repo: str, source: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    url = f"https://raw.githubusercontent.com/{repo}/{source}"
    with urllib.request.urlopen(url, timeout=25) as response, dest.open("wb") as output:
        shutil.copyfileobj(response, output)


def _stage_firmware(stage: Path) -> None:
    firmware = stage / "lib/firmware"
    for base, suffixes in _WIFI_FILES.items():
        for suffix in suffixes:
            name = base + suffix
            dest = firmware / "brcm" / name
            _download(_WIFI, f"debian/added-firmware/brcm/{name}", dest)
            for alias in _WIFI_ALIASES[base]:
                (dest.parent / f"{alias}.{_ZERO}{suffix}").hardlink_to(dest)
    for vendor, name, target in (
        ("broadcom", "BCM43430B0.hcd", "BCM43430B0.hcd"),
        ("broadcom", "BCM43430A1.hcd", "BCM43430A1.hcd"),
        ("synaptics", "SYN43430A1.hcd", f"BCM43430A1.{_ZERO}.hcd"),
        ("synaptics", "SYN43430B0.hcd", "SYN43430B0.hcd"),
        ("broadcom", "LICENSE.cypress", "LICENSE.cypress"),
        ("synaptics", "LICENSE.synaptics", "LICENSE.synaptics"),
    ):
        _download(_BT, f"debian/firmware/{vendor}/{name}", firmware / "brcm" / target)
    for name in ("regulatory.db", "regulatory.db.p7s"):
        for source in (Path("/lib/firmware") / name, Path("/usr/lib/firmware") / name):
            if source.is_file():
                _copy(source, firmware / name)
                break


def _source_roots() -> list[Path]:
    if root := os.environ.get("OSFABRICUM_TINYDESK_SOURCES"):
        return [Path(root)]
    return [_ROOT / ".tinydesk-sources", _ROOT.parent]


def _compile(stage: Path, work: Path, jobs: int) -> Path:
    bin_dir = stage / "usr/bin"
    bin_dir.mkdir(parents=True)
    for repo, binary in (("nanodhcp", "nanodhcp"), ("nanoDNS", "nanodns")):
        source = next(
            (root / repo for root in _source_roots() if (root / repo / "Cargo.toml").is_file()),
            None,
        )
        if source is None:
            raise ValueError(f"checkout {repo} under OSFABRICUM_TINYDESK_SOURCES")
        target = work / repo
        subprocess.run(
            [
                "cargo",
                "build",
                "--release",
                "--locked",
                "--offline",
                "--jobs",
                str(jobs),
                "--manifest-path",
                source / "Cargo.toml",
                "--target-dir",
                target,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=240,
        )
        _copy(target / "release" / binary, bin_dir / binary)
        for notice in source.glob("LICENSE*"):
            _copy(notice, stage / "usr/share/doc" / binary / notice.name)

    flags = shlex.split(subprocess.check_output(["fltk-config", "--cxxflags"], text=True))
    libraries = shlex.split(subprocess.check_output(["fltk-config", "--ldflags"], text=True))
    settings = bin_dir / "tinydesk-settings"
    subprocess.run(
        [
            "g++",
            "-std=c++20",
            "-pthread",
            "-Wall",
            "-Wextra",
            "-Os",
            "-s",
            *flags,
            _CATALOG / "settings.cpp",
            "-o",
            settings,
            *libraries,
            "-lX11",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )
    return settings


@register("tinydesk-controls")
def build_tinydesk_controls(
    *,
    arch: str,
    store_root: Path,
    db_url: str | None = None,
    jobs: int = 4,
) -> TinyDeskAppBuildResult:
    name = "tinydesk-controls"
    version = "1.0.6"
    if arch != "aarch64":
        return TinyDeskAppBuildResult(False, error=f"{name} requires an ARM64 Debian worker")
    with tempfile.TemporaryDirectory(prefix="osfab-tinydesk-controls-") as tmp:
        work = Path(tmp)
        stage = work / "stage"
        try:
            env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
            for command in (
                ["apt-get", "update", "-qq"],
                ["apt-get", "install", "-y", "-qq", "--no-install-recommends", *_APT],
            ):
                subprocess.run(
                    command, check=True, capture_output=True, text=True, timeout=360, env=env
                )
            settings = _compile(stage, work, jobs)
            icon_loaders = list(Path("/usr/lib/aarch64-linux-gnu/imlib2/loaders").glob("xpm.so"))
            _stage_runtime([*map(Path, _PROGRAMS), *icon_loaders, settings], stage)
            for resource in _DATA:
                _copy(Path(resource), stage / resource.lstrip("/"))
            for relative in (
                "etc/dbus-1/system.d",
                "etc/bluetooth",
                "usr/share/dbus-1/interfaces",
                "usr/lib/aarch64-linux-gnu/gconv",
            ):
                (stage / relative).mkdir(parents=True, exist_ok=True)
            bus_config = stage / "usr/share/dbus-1/system.conf"
            bus_config.write_text(
                bus_config.read_text().replace(
                    "<user>messagebus</user>",
                    "<user>root</user>",
                )
            )
            _stage_firmware(stage)
            for source, dest in _CONTROL_FILES.items():
                _copy(_CATALOG / source, stage / dest)
            for debian_package in (
                "tint2",
                "bluez",
                "wpasupplicant",
                "alsa-utils",
                "iproute2",
                "kmod",
                "xdotool",
            ):
                copyright_file = Path("/usr/share/doc") / debian_package / "copyright"
                _copy(copyright_file, stage / copyright_file.relative_to("/"))
            (stage / _CONTROL_FILES["init-controls.sh"]).chmod(0o755)
            data = stage / "usr/share/tinydesk"
            data.mkdir(parents=True, exist_ok=True)
            now = datetime.datetime.now(datetime.UTC)
            (data / "build-year").write_text(f"{now.year}\n")
            (data / "build-date").write_text(now.strftime("%Y-%m-%d %H:%M:%S\n"))

            inputs = hashlib.sha256()
            for path in sorted(stage.rglob("*")):
                if path.is_file():
                    inputs.update(str(path.relative_to(stage)).encode())
                    inputs.update(hashlib.sha256(path.read_bytes()).digest())
            source_hash = inputs.hexdigest()
            package = build_ofpkg(
                name=name,
                version=version,
                arch=arch,
                destdir=stage,
                output_dir=work,
                build_system="debian-binary",
                source_hash=source_hash,
            )
            artifact = ingest_blob(
                data=package.read_bytes(),
                store_root=store_root,
                store_key=f"packages/{name}/{version}/{arch}/{package.name}",
                kind="package",
                name=name,
                version=version,
                arch=arch,
                media_type="application/zip",
                db_url=db_url,
                retention_class="permanent",
                input_hash=source_hash,
            )
            return TinyDeskAppBuildResult(True, artifact_id=artifact.id)
        except subprocess.CalledProcessError as error:
            return TinyDeskAppBuildResult(
                False,
                error=f"{error.cmd[0]} exited {error.returncode}: "
                f"{(error.stderr or error.stdout or '')[-4500:]}",
            )
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            return TinyDeskAppBuildResult(False, error=str(error))
