"""The Alembic migration chain runs cleanly and matches the ORM models (G-23).

Historically the chain was broken from scratch: ``0001`` uses
``metadata.create_all`` (building the *current* model schema), so the
incremental ``add_column`` migrations collided ("duplicate column"). M25 guards
every incremental migration (matching the convention established in ``0002``)
so ``alembic upgrade head`` runs on a fresh database, creates every model table
and column, and seeds the fixed enumerations. This test is the permanent guard.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.orm import Session

from osfabricum.db.engine import _sync_url
from osfabricum.db.models import Artifact, Base, Package, PackageVersion
from osfabricum.resolver import resolve_plan

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_postgres_migrations_use_the_installed_sync_driver() -> None:
    address = "user:example+asyncpg@host/database"
    assert _sync_url(f"postgresql+asyncpg://{address}") == f"postgresql+psycopg2://{address}"
    assert _sync_url(f"postgresql://{address}") == f"postgresql+psycopg2://{address}"


def _cfg(db_url: str) -> Config:
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    return cfg


def test_upgrade_head_matches_models_and_seeds(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    db_url = f"sqlite:///{tmp_path / 'mig.db'}"
    monkeypatch.setenv("OSFABRICUM_DB_URL", db_url)

    command.upgrade(_cfg(db_url), "head")

    engine = sa.create_engine(db_url)
    try:
        insp = sa.inspect(engine)
        db_tables = set(insp.get_table_names())

        # Every model table exists in the migrated database.
        missing_tables = set(Base.metadata.tables) - db_tables
        assert not missing_tables, f"migrated DB missing model tables: {missing_tables}"

        # Every model column exists in the migrated database (drift guard).
        for table_name, table in Base.metadata.tables.items():
            db_cols = {c["name"] for c in insp.get_columns(table_name)}
            model_cols = {c.name for c in table.columns}
            assert not (model_cols - db_cols), (
                f"{table_name} missing columns in migrated DB: {model_cols - db_cols}"
            )

        # The fixed enumerations were seeded by migration 0006.
        with engine.connect() as conn:
            classes = conn.execute(sa.text("SELECT count(*) FROM distribution_classes")).scalar()
            schemes = conn.execute(sa.text("SELECT count(*) FROM boot_schemes")).scalar()
            configs = conn.scalar(sa.text("SELECT count(*) FROM distribution_config_values"))
        assert classes == 11
        assert schemes == 8
        assert configs
    finally:
        engine.dispose()


def test_upgrade_then_downgrade_roundtrip(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    db_url = f"sqlite:///{tmp_path / 'rt.db'}"
    monkeypatch.setenv("OSFABRICUM_DB_URL", db_url)
    cfg = _cfg(db_url)

    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0005")  # undo every universal-model migration (M25+)

    engine = sa.create_engine(db_url)
    try:
        tables = set(sa.inspect(engine).get_table_names())
        assert "distribution_classes" not in tables
        assert "package_sets" not in tables
        assert "profile_versions" not in tables
    finally:
        engine.dispose()

    command.upgrade(cfg, "head")  # back up cleanly
    engine = sa.create_engine(db_url)
    try:
        tables = set(sa.inspect(engine).get_table_names())
        assert "distribution_classes" in tables
        assert "profile_versions" in tables
    finally:
        engine.dispose()


def test_upgrade_ocultum_limits_the_minimal_plan_to_zero_2w(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_url = f"sqlite:///{tmp_path / 'ocultum.db'}"
    monkeypatch.setenv("OSFABRICUM_DB_URL", db_url)
    cfg = _cfg(db_url)
    command.upgrade(cfg, "0062")
    command.upgrade(cfg, "head")

    plan = resolve_plan("ocultum", "minimal", "rpi-zero-2w", db_url=db_url)
    assert plan.arch == "aarch64"
    assert plan.kernel is not None
    assert plan.kernel.name == "linux-ocultum-zero2w"
    assert {package.name for package in plan.packages} == {"busybox", "ocultum-shell"}
    assert {"bootcode.bin", "start.elf", "fixup.dat"} <= {
        firmware.filename for firmware in plan.firmware
    }
    for profile in ("minimal", "communicator", "dev"):
        with pytest.raises(ValueError, match="requires board 'rpi-zero-2w'"):
            resolve_plan("ocultum", profile, "qemu-x86_64", db_url=db_url)

    command.downgrade(cfg, "0063")
    text_only = resolve_plan("ocultum", "minimal", "rpi-zero-2w", db_url=db_url)
    assert {package.name for package in text_only.packages} == {"busybox"}

    command.downgrade(cfg, "0062")
    legacy = resolve_plan("ocultum", "minimal", "rpi-zero-2w", db_url=db_url)
    assert {"systemd", "weston", "phosh"} <= {package.name for package in legacy.packages}
    assert legacy.kernel is not None
    assert legacy.kernel.name == "linux-rpi"


def test_tinydesk_https_upgrade_rebuilds_only_default_legacy_dillo(
    tmp_path: Path, monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    db_url = f"sqlite:///{tmp_path / 'dillo.db'}"
    monkeypatch.setenv("OSFABRICUM_DB_URL", db_url)
    cfg = _cfg(db_url)
    command.upgrade(cfg, "0054")

    engine = sa.create_engine(db_url)
    try:
        with Session(engine) as session:
            default = session.scalars(
                sa.select(PackageVersion)
                .join(Package)
                .where(Package.name == "dillo", PackageVersion.version == "latest")
            ).one()
            legacy = Artifact(
                kind="package", name="dillo", version="3.0.5-7.1",
                store_key="packages/dillo/3.0.5-7.1/aarch64/dillo-3.0.5-7.1-aarch64.ofpkg",
                blob_sha256="a" * 64,
            )
            session.add(legacy)
            session.flush()
            default.artifact_id = legacy.id
            pinned = PackageVersion(
                package_id=default.package_id, arch_id=default.arch_id,
                version="3.0.5-7.1", artifact_id=legacy.id,
            )
            session.add(pinned)
            session.flush()
            default_id, pinned_id, legacy_id = default.id, pinned.id, legacy.id
            session.commit()

        command.upgrade(cfg, "0055")
        with Session(engine) as session:
            default = session.get(PackageVersion, default_id)
            pinned = session.get(PackageVersion, pinned_id)
            assert default is not None and default.artifact_id is None
            assert pinned is not None and pinned.artifact_id == legacy_id
            assert session.get(Artifact, legacy_id) is not None
    finally:
        engine.dispose()
