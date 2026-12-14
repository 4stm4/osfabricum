"""Blob ingest into the content-addressed store."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING

from sqlalchemy import select

from osfabricum.db.models import Artifact
from osfabricum.db.session import sync_session
from osfabricum.store.layout import blob_path, compute_sha256, ref_path

if TYPE_CHECKING:
    from osfabricum.repro.chain import ReproRecord


def ingest_blob(
    data: bytes,
    store_root: Path,
    store_key: str,
    kind: str,
    name: str,
    version: str | None = None,
    arch: str | None = None,
    expected_sha256: str | None = None,
    db_url: str | None = None,
    retention_class: str = "staging",
    media_type: str | None = None,
    input_hash: str | None = None,
    repro_record: ReproRecord | None = None,
) -> Artifact:
    """Write *data* into the store and create an Artifact metadata row.

    If *expected_sha256* is given and does not match the computed digest the
    blob is rejected and ``ValueError`` is raised — the store is not modified.

    If a blob with the same sha256 already exists it is not written again
    (content-dedup). If an Artifact row already exists for *store_key* it is
    returned unchanged.

    Parameters
    ----------
    input_hash:
        SHA-256 hex of the :class:`~osfabricum.repro.chain.InputManifest`
        that produced this blob.  Stored in ``Artifact.input_hash`` for
        traceability (M13).
    repro_record:
        Full :class:`~osfabricum.repro.chain.ReproRecord`.  When provided
        it is serialized and merged into ``Artifact.metadata_json["repro"]``.
    """
    actual_sha256 = compute_sha256(data)
    if expected_sha256 is not None and expected_sha256 != actual_sha256:
        raise ValueError(
            f"sha256 mismatch for '{store_key}': expected {expected_sha256}, got {actual_sha256}"
        )

    dest = blob_path(store_root, actual_sha256)
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)

    artifact = Artifact(
        kind=kind,
        name=name,
        version=version,
        arch=arch,
        store_key=store_key,
        blob_sha256=actual_sha256,
        size_bytes=len(data),
        media_type=media_type,
        retention_class=retention_class,
        input_hash=input_hash,
        metadata_json={"repro": repro_record.to_dict()} if repro_record is not None else None,
    )
    return _register_artifact(artifact, store_root, db_url)


def ingest_file(
    source: Path,
    store_root: Path,
    store_key: str,
    *,
    kind: str,
    name: str,
    arch: str,
    media_type: str,
    db_url: str | None,
) -> Artifact:
    """Copy a large artifact in chunks, then publish the complete blob atomically."""
    store_root.mkdir(parents=True, exist_ok=True)
    sha256 = hashlib.sha256()
    size = 0
    with NamedTemporaryFile(dir=store_root, prefix=".ingest-", delete=False) as staged:
        temp = Path(staged.name)
        try:
            with source.open("rb") as original:
                while chunk := original.read(4 * 1024 * 1024):
                    staged.write(chunk)
                    sha256.update(chunk)
                    size += len(chunk)
            os.fchmod(staged.fileno(), 0o644)
            staged.close()
            dest = blob_path(store_root, sha256.hexdigest())
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists():
                temp.replace(dest)
        finally:
            temp.unlink(missing_ok=True)

    artifact = Artifact(
        kind=kind,
        name=name,
        arch=arch,
        store_key=store_key,
        blob_sha256=sha256.hexdigest(),
        size_bytes=size,
        media_type=media_type,
        retention_class="staging",
    )
    return _register_artifact(artifact, store_root, db_url)


def _register_artifact(artifact: Artifact, store_root: Path, db_url: str | None) -> Artifact:
    dest = blob_path(store_root, artifact.blob_sha256)
    ref = ref_path(store_root, artifact.store_key)
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.unlink(missing_ok=True)
    ref.symlink_to(os.path.relpath(dest, ref.parent))

    with sync_session(db_url) as session:
        existing = session.scalar(select(Artifact).where(Artifact.store_key == artifact.store_key))
        if existing is not None:
            if existing.blob_sha256 == artifact.blob_sha256:
                return existing
            # Content changed — update the row in-place so the store_key always
            # reflects the current blob (mutable store keys like composed rootfs/image).
            existing.blob_sha256 = artifact.blob_sha256
            existing.size_bytes = artifact.size_bytes
            if artifact.input_hash is not None:
                existing.input_hash = artifact.input_hash
            if artifact.metadata_json is not None:
                existing.metadata_json = artifact.metadata_json
            session.commit()
            session.refresh(existing)
            return existing
        session.add(artifact)
        session.commit()
        session.refresh(artifact)
        return artifact
