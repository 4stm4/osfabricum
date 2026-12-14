"""Select Raspberry Pi Zero 2 W device modules from the matching kernel build."""

from __future__ import annotations

import gzip
import lzma
import re
import shutil
import subprocess
import tarfile
import tempfile
from collections import deque
from pathlib import Path, PurePosixPath

_DRIVERS = {
    "brcmfmac",
    "hci_uart",
    "btusb",
    "snd_bcm2835",
    "snd_usb_audio",
    "cdc_ether",
    "rndis_host",
}
_MODULE_NAME = re.compile(r"(.+)\.ko(?:\.(xz|gz))?$")
_BUILTIN_METADATA = {"modules.builtin", "modules.builtin.modinfo", "modules.order"}


def _module_name(path: PurePosixPath) -> str:
    match = _MODULE_NAME.fullmatch(path.name)
    return match[1].replace("-", "_") if match else ""


def install_device_modules(archive: Path, stage: Path) -> int:
    """Copy the requested module set and its hard dependencies, then index it."""
    with tempfile.TemporaryDirectory(prefix="osfab-tinydesk-modules-") as tmp:
        files: dict[str, Path] = {}
        metadata: list[tuple[Path, Path]] = []
        version: str | None = None
        with tarfile.open(archive, "r|gz") as tar:
            for member in tar:
                path = PurePosixPath(member.name)
                if (
                    not member.isfile()
                    or path.parts[:2] != ("lib", "modules")
                    or len(path.parts) < 4
                    or ".." in path.parts
                ):
                    continue
                name = _module_name(path)
                if (not name or name in files) and path.name not in _BUILTIN_METADATA:
                    continue
                dest = Path(tmp, *path.parts)
                if dest.exists():
                    continue
                if version is not None and version != path.parts[2]:
                    raise ValueError("expected a single kernel module release")
                version = path.parts[2]
                dest.parent.mkdir(parents=True, exist_ok=True)
                member_stream = tar.extractfile(member)
                if member_stream is None:
                    raise ValueError(f"cannot read kernel module archive member {member.name!r}")
                with member_stream, dest.open("wb") as output:
                    shutil.copyfileobj(member_stream, output)
                if name:
                    files[name] = dest
                else:
                    metadata.append((dest, stage / path))

        if not version:
            raise ValueError("TinyDesk kernel archive contains no modules")
        builtins: set[str] = set()
        for metadata_file, dest in metadata:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(metadata_file, dest)
            if metadata_file.name == "modules.builtin":
                builtins.update(
                    _module_name(PurePosixPath(line))
                    for line in metadata_file.read_text().splitlines()
                )

        todo = deque(sorted(_DRIVERS))
        installed: set[str] = set()
        while todo:
            name = todo.popleft()
            if name in builtins or name in installed:
                continue
            source = files.get(name)
            if source is None:
                raise ValueError(f"kernel {version} does not provide TinyDesk module {name}")
            data = source.read_bytes()
            if source.suffix == ".xz":
                data = lzma.decompress(data)
            elif source.suffix == ".gz":
                data = gzip.decompress(data)
            match = re.search(rb"(?:^|\0)depends=([^\0]+)\0", data)
            if match:
                todo.extend(item.replace("-", "_") for item in match[1].decode().split(","))
            dest = stage / source.relative_to(tmp)
            if dest.suffix in {".xz", ".gz"}:
                dest = dest.with_suffix("")
            dest.parent.mkdir(parents=True, exist_ok=True)
            # The initramfs is compressed as a whole and modprobe can load
            # the ELF directly without a runtime decompressor.
            dest.write_bytes(data)
            installed.add(name)

        # Only keep references to modules actually shipped in this image.
        order = stage / "lib/modules" / version / "modules.order"
        if order.exists():
            order.write_text(
                "".join(
                    f"{line}\n"
                    for line in order.read_text().splitlines()
                    if _module_name(PurePosixPath(line)) in installed
                )
            )
        subprocess.run(["depmod", "-b", stage, version], check=True, capture_output=True, text=True)
        return len(installed)
