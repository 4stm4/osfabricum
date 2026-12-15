"""Build and package AOSP for a Cuttlefish host."""

from __future__ import annotations

import fcntl
import os
import platform
import shutil
import signal
import subprocess
import tarfile
import time
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import BinaryIO

from osfabricum.aosp import BRANCH, LITE_PRODUCT, MANIFEST, lunch_target, product_for
from osfabricum.store.ingest import ingest_file


@dataclass
class CuttlefishResult:
    logs: list[str]
    success: bool = False
    error: str | None = None
    artifact_id: str | None = None


@contextmanager
def _checkout_lock(root: Path, check_running: Callable[[], None]) -> Iterator[None]:
    with (root / ".checkout.lock").open("a") as lock:
        while True:
            check_running()
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(2)
        yield


def _command(
    args: list[str],
    checkout: Path,
    logs: list[str],
    check_running: Callable[[], None],
    *,
    env: dict[str, str] | None = None,
    output: BinaryIO | None = None,
    label: str | None = None,
) -> None:
    check_running()
    label = label or (" ".join(args[:2]) if args[0] == "repo" else "AOSP build")
    logs.append(f"[aosp] {label}")
    with TemporaryFile() as command_log:
        with subprocess.Popen(
            args,
            cwd=checkout,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=output if output is not None else command_log,
            stderr=command_log,
            start_new_session=True,
        ) as process:
            try:
                while True:
                    check_running()
                    try:
                        status = process.wait(timeout=2)
                        break
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if process.poll() is None:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        with suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGKILL)
            length = command_log.seek(0, os.SEEK_END)
            command_log.seek(max(0, length - 128 * 1024))
            logs.extend(command_log.read().decode(errors="replace").splitlines()[-400:])
            if status != 0:
                raise RuntimeError(f"{label} exited with status {status}")


def _bundle_outputs(dist: Path, manifest: Path, output: Path, product: str) -> None:
    images = [
        path
        for path in dist.glob("*.zip")
        if path.name.startswith((f"{product}-img", f"{product}_debug-img"))
    ]
    if len(images) != 1:
        raise ValueError(f"Expected one Cuttlefish image ZIP in dist, found {len(images)}")
    host = dist / "cvd-host_package.tar.gz"

    with zipfile.ZipFile(images[0]) as image_zip:
        names = set(image_zip.namelist())
        if "boot.img" not in names or not names.intersection({"system.img", "super.img"}):
            raise ValueError("Cuttlefish image ZIP lacks boot.img or the system partition")
    with tarfile.open(host, "r|gz") as package:
        if not any(member.name.removeprefix("./") == "bin/launch_cvd" for member in package):
            raise ValueError("Cuttlefish host package lacks bin/launch_cvd")

    with tarfile.open(output, "w") as archive:
        for source, name in (
            (images[0], "images.zip"),
            (host, host.name),
            (manifest, "manifest.xml"),
        ):
            archive.add(source, arcname=name, recursive=False)


def _install_lite_product(checkout: Path) -> None:
    recipe = files("osfabricum.aosp").joinpath("lite")
    destination = checkout / "device" / "osfabricum" / "cuttlefish_lite"
    destination.mkdir(parents=True, exist_ok=True)
    # Write the product registration after the files it references.
    for name in ("Android.bp", "osfabricum-lite.conf", f"{LITE_PRODUCT}.mk", "AndroidProducts.mk"):
        target = destination / name
        content = recipe.joinpath(name).read_bytes()
        if target.is_file() and target.read_bytes() == content:
            continue
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_bytes(content)
        temporary.replace(target)


def build_cuttlefish(
    *,
    build_id: str,
    arch: str,
    variant: object = None,
    jobs: int,
    store_root: Path,
    db_url: str | None,
    check_running: Callable[[], None],
) -> CuttlefishResult:
    """Sync a dedicated checkout, build AOSP, and publish the image bundle."""
    logs: list[str] = []
    product = product_for(arch, variant)
    if product is None:
        return CuttlefishResult(
            logs=logs, error=f"Unsupported Cuttlefish target for {arch!r} with variant {variant!r}"
        )
    machine = platform.machine().lower()
    host_arch = {"arm64": "aarch64", "amd64": "x86_64"}.get(machine, machine)
    if platform.system() != "Linux" or host_arch != arch:
        return CuttlefishResult(logs=logs, error=f"This AOSP target requires a Linux {arch} worker")
    work_dir = os.environ.get("OSFABRICUM_AOSP_WORK_DIR")
    if not work_dir:
        return CuttlefishResult(logs=logs, error="Set OSFABRICUM_AOSP_WORK_DIR on the AOSP worker")
    if shutil.which("repo") is None:
        return CuttlefishResult(
            logs=logs, error="Install Google's repo launcher on the AOSP worker"
        )

    root = Path(work_dir).expanduser().resolve()
    checkout = root / "source"
    try:
        checkout.mkdir(parents=True, exist_ok=True)
        with (
            _checkout_lock(root, check_running),
            TemporaryDirectory(dir=root, prefix="cuttlefish-") as temporary,
        ):
            work = Path(temporary)
            dist = work / "dist"
            dist.mkdir()
            manifest = work / "manifest.xml"
            _command(
                [
                    "repo",
                    "init",
                    "--partial-clone",
                    "--no-use-superproject",
                    "-u",
                    MANIFEST,
                    "-b",
                    BRANCH,
                ],
                checkout,
                logs,
                check_running,
            )
            _command(
                ["repo", "sync", "-c", "--no-tags", f"-j{min(jobs, 8)}"],
                checkout,
                logs,
                check_running,
            )
            with manifest.open("wb") as output:
                _command(["repo", "manifest", "-r"], checkout, logs, check_running, output=output)
            build_output = checkout / "out"
            if product == LITE_PRODUCT:
                _install_lite_product(checkout)
                # The lite product inherits the standard product's device.
                build_output = checkout / "out-lite"
            _command(
                [
                    "bash",
                    "-c",
                    'source build/envsetup.sh && lunch "$1" && m -j"$2" dist updatepackage',
                    "osfabricum-aosp",
                    lunch_target(product),
                    str(jobs),
                ],
                checkout,
                logs,
                check_running,
                env={**os.environ, "DIST_DIR": str(dist), "OUT_DIR": str(build_output)},
            )
            check_running()
            bundle = work / "aosp-cuttlefish.tar"
            _bundle_outputs(dist, manifest, bundle, product)
            check_running()
            artifact = ingest_file(
                bundle,
                store_root,
                f"builds/{build_id}/{bundle.name}",
                kind="image",
                name=f"aosp-cuttlefish-{arch}",
                arch=arch,
                media_type="application/x-tar",
                db_url=db_url,
            )
    except (OSError, RuntimeError, ValueError, tarfile.TarError, zipfile.BadZipFile) as exc:
        return CuttlefishResult(logs=logs, error=str(exc))
    return CuttlefishResult(logs=logs, success=True, artifact_id=artifact.id)
