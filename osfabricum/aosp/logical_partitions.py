"""Read and replace linear extents in a raw Android super image."""

from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from struct import unpack, unpack_from
from typing import BinaryIO

_SECTOR = 512
_CHUNK = 4 * 1024**2


def _selected_extents(image: BinaryIO, names: tuple[str, ...]) -> dict[str, list[tuple[int, int]]]:
    image.seek(4096)  # Reserved space before the primary LP geometry.
    geometry = image.read(52)
    magic, length, checksum, slot_size, slots, block_size = unpack("<II32sIII", geometry)
    if (
        magic != 0x616C4467
        or length != len(geometry)
        or sha256(geometry[:8] + bytes(32) + geometry[40:]).digest() != checksum
        or not 0 < slots <= 3
        or block_size != 4096
        or not 0 < slot_size <= 1024**2
    ):
        raise ValueError("Invalid logical partition geometry")

    image.seek(12288)  # Geometry blocks precede primary metadata slot zero.
    slot = image.read(slot_size)
    magic, major, _, size, checksum, table_size, table_hash = unpack_from("<IHHI32sI32s", slot)
    header = slot[:size]
    table = slot[size : size + table_size]
    if (
        magic != 0x414C5030
        or major != 10
        or not 128 <= size <= slot_size
        or sha256(header[:12] + bytes(32) + header[44:]).digest() != checksum
        or sha256(table).digest() != table_hash
    ):
        raise ValueError("Invalid logical partition metadata")

    part_offset, count, part_stride, extent_offset, extents, extent_stride = unpack_from(
        "<IIIIII", header, 80
    )
    if (
        part_stride < 52
        or extent_stride < 24
        or part_offset + count * part_stride > len(table)
        or extent_offset + extents * extent_stride > len(table)
    ):
        raise ValueError("Malformed logical partition tables")

    image_size = image.seek(0, 2)
    selected: dict[str, list[tuple[int, int]]] = {}
    for part in range(count):
        label, _, first, extent_count, _ = unpack_from(
            "<36sIIII", table, part_offset + part_stride * part
        )
        name = label.rstrip(b"\0").decode("ascii").removesuffix("_a")
        if name not in names or not extent_count:
            continue
        if name in selected or first + extent_count > extents:
            raise ValueError(f"Invalid extents for {name}")
        spans = []
        for index in range(first, first + extent_count):
            sectors, kind, sector, device = unpack_from(
                "<QIQI", table, extent_offset + extent_stride * index
            )
            start, length = sector * _SECTOR, sectors * _SECTOR
            if kind != 0 or device != 0 or not length or start + length > image_size:
                raise ValueError(f"Unsupported logical partition extent for {name}")
            spans.append((start, length))
        selected[name] = spans
    if selected.keys() != set(names):
        raise ValueError("The base image is missing required logical partitions")
    return selected


def copy_partitions(
    super_image: Path,
    directory: Path,
    names: tuple[str, ...],
    check_running: Callable[[], None],
    *,
    replace: bool = False,
) -> None:
    """Copy partitions to files, or replace their contents without changing LP metadata."""
    with super_image.open("r+b" if replace else "rb") as image:
        for name, spans in _selected_extents(image, names).items():
            path = directory / f"{name}.img"
            if replace and path.stat().st_size != sum(length for _, length in spans):
                raise ValueError(f"Replacement size does not match the extents for {name}")
            with path.open("rb" if replace else "wb") as partition:
                source, target = (partition, image) if replace else (image, partition)
                for offset, length in spans:
                    image.seek(offset)
                    while length:
                        check_running()
                        data = source.read(min(_CHUNK, length))
                        if not data:
                            raise ValueError(f"Short read in logical partition {name}")
                        target.write(data)
                        length -= len(data)
