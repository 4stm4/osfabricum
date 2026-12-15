"""Repack the pinned ARM64 Android CI image as a Cuttlefish Lite ZIP."""

from __future__ import annotations

import os
import platform
import shutil
import struct
import sys
import tarfile
import zipfile
from collections.abc import Callable
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory

from osfabricum.aosp import REPACK_BASE_BUILD, REPACK_INPUTS, REPACK_VARIANT
from osfabricum.aosp.build import CuttlefishResult, _command
from osfabricum.aosp.logical_partitions import copy_partitions
from osfabricum.aosp.repack_filesystems import REMOVED
from osfabricum.store.ingest import ingest_file

_CHANGED = tuple(REMOVED)
_ZIP_MEMBERS = ("super.img", "vbmeta_system.img")
_TOOL_FILES = {
    "bin/avbtool",
    "bin/fec",
    "lib64/libc++.so",
    "lib64/libc_musl.so",
    "lib64/libfec_rs.so",
}
_KEY = "aosp-testkey-rsa4096.pem"


def _check_inputs(inputs: Path, check_running: Callable[[], None]) -> None:
    for name, expected in REPACK_INPUTS.items():
        check_running()
        with (inputs / name).open("rb") as file:
            if file_digest(file, "sha256").hexdigest() != expected:
                raise ValueError(f"{name} does not match Android CI build {REPACK_BASE_BUILD}")


def _extract_tools(host_package: Path, tools: Path) -> None:
    remaining = set(_TOOL_FILES)
    with tarfile.open(host_package, "r|gz") as archive:
        for item in archive:
            path = item.name.removeprefix("./")
            if path not in remaining:
                continue
            source = archive.extractfile(item)
            if source is None or not item.isfile():
                raise ValueError(f"Invalid Cuttlefish tool file {path}")
            output = tools / path
            output.parent.mkdir(parents=True, exist_ok=True)
            with source, output.open("wb") as destination:
                shutil.copyfileobj(source, destination)
            output.chmod(item.mode & 0o755)
            remaining.remove(path)
            if not remaining:
                break
    if remaining:
        raise ValueError(f"Cuttlefish host package lacks {', '.join(sorted(remaining))}")


def _repack(
    inputs: Path,
    work: Path,
    jobs: int,
    logs: list[str],
    check_running: Callable[[], None],
) -> Path:
    _check_inputs(inputs, check_running)
    original_zip = inputs / "images.zip"
    tools = work / "tools"
    _extract_tools(inputs / "cvd-host_package.tar.gz", tools)
    original = work / "original"
    final = work / "final"
    original.mkdir()
    final.mkdir()
    env = {**os.environ, "PATH": str(tools / "bin") + os.pathsep + os.environ.get("PATH", "")}

    def run(label: str, *args: str, cwd: Path = work) -> None:
        _command(list(args), cwd, logs, check_running, env=env, label=label)

    with zipfile.ZipFile(original_zip) as archive:
        for name in _ZIP_MEMBERS:
            with archive.open(name) as source, (work / name).open("wb") as destination:
                shutil.copyfileobj(source, destination)
    raw = work / "super.raw"
    run(
        "Check AVB tools",
        "avbtool",
        "add_hashtree_footer",
        "--calc_max_image_size",
        "--partition_size",
        str(64 * 1024**2),
        "--hash_algorithm",
        "sha256",
        "--fec_num_roots",
        "2",
    )
    run("Expand Android sparse super.img", "simg2img", str(work / "super.img"), str(raw))
    copy_partitions(raw, original, _CHANGED, check_running)
    key = str(inputs / _KEY)
    run(
        "Build native Home and defaults overlay",
        sys.executable,
        "-m",
        "osfabricum.aosp.repack_apks",
        str(work),
        key,
    )
    run(
        "Rebuild EROFS for the minimal Android image",
        "fakeroot",
        "--",
        sys.executable,
        "-m",
        "osfabricum.aosp.repack_filesystems",
        str(work),
        str(min(max(1, jobs), 2)),
    )

    metadata = work / "vbmeta_system.img"
    # The pinned CI image uses these AVB parameters for system and product.
    rollback_index = struct.unpack_from(">Q", metadata.read_bytes(), 112)[0]
    salt = "6286c147c5d8bfe92cd410f8b076a3f5de0634d27b6ecff545f6bc93b3875a16"
    descriptors = ["--include_descriptors_from_image", str(metadata)]
    for part in _CHANGED:
        output = final / f"{part}.img"
        run(
            f"Sign {part} and regenerate FEC",
            "avbtool",
            "add_hashtree_footer",
            "--image",
            str(output),
            "--partition_name",
            part,
            "--partition_size",
            str((original / output.name).stat().st_size),
            "--hash_algorithm",
            "sha256",
            "--salt",
            salt,
            "--fec_num_roots",
            "2",
            "--algorithm",
            "SHA256_RSA4096",
            "--key",
            key,
        )
        descriptors.extend(("--include_descriptors_from_image", str(output)))
    vbmeta = final / metadata.name
    run(
        "Sign vbmeta_system",
        "avbtool",
        "make_vbmeta_image",
        "--output",
        str(vbmeta),
        "--padding_size",
        "4096",
        "--rollback_index",
        str(rollback_index),
        "--algorithm",
        "SHA256_RSA4096",
        "--key",
        key,
        *descriptors,
    )
    run(
        "Verify AVB and partition hashtrees",
        "avbtool",
        "verify_image",
        "--image",
        str(vbmeta),
        "--key",
        key,
    )
    copy_partitions(raw, final, _CHANGED, check_running, replace=True)
    run("Pack sparse super.img", "img2simg", str(raw), str(final / "super.img"))

    output = work / f"cuttlefish-arm64-lite-repack-{REPACK_BASE_BUILD}.zip"
    shutil.copyfile(original_zip, output)
    run("Write downloadable ZIP", "zip", "-q", "-6", str(output), *_ZIP_MEMBERS, cwd=final)
    run("Verify ZIP checksums", "unzip", "-tq", str(output))
    return output


def repack_cuttlefish(
    *,
    build_id: str,
    arch: str,
    variant: object,
    jobs: int,
    store_root: Path,
    db_url: str | None,
    check_running: Callable[[], None],
) -> CuttlefishResult:
    logs: list[str] = []
    if (
        arch != "aarch64"
        or variant != REPACK_VARIANT
        or platform.system() != "Linux"
        or platform.machine().lower() not in {"aarch64", "arm64"}
    ):
        return CuttlefishResult(logs=logs, error="Lite repack requires a Linux ARM64 worker")
    configured = os.environ.get("OSFABRICUM_AOSP_REPACK_INPUT_DIR")
    if not configured:
        return CuttlefishResult(
            logs=logs, error="Set OSFABRICUM_AOSP_REPACK_INPUT_DIR on the worker"
        )
    try:
        store_root.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=store_root, prefix=".aosp-repack-") as temporary:
            output = _repack(
                Path(configured).resolve(), Path(temporary).resolve(), jobs, logs, check_running
            )
            check_running()
            artifact = ingest_file(
                output,
                store_root,
                f"builds/{build_id}/{output.name}",
                kind="image",
                name=output.stem,
                arch=arch,
                media_type="application/zip",
                db_url=db_url,
            )
    except (
        OSError,
        RuntimeError,
        ValueError,
        struct.error,
        tarfile.TarError,
        zipfile.BadZipFile,
    ) as exc:
        return CuttlefishResult(logs=logs, error=str(exc))
    return CuttlefishResult(logs=logs, success=True, artifact_id=artifact.id)
