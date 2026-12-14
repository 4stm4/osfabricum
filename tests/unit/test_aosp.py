"""Cuttlefish queue routing and archive publication with simulated build outputs."""

from __future__ import annotations

import io
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pyjobkit.backends.sql.schema import metadata as queue_metadata

from apps.api.app import create_app
from osfabricum import aosp, orchestrator
from osfabricum.aosp import build as aosp_builder
from osfabricum.db.engine import make_sync_engine
from osfabricum.db.models import Architecture, Base
from osfabricum.db.seed_data import seed_boards_from_yaml, seed_distribution_catalog
from osfabricum.db.session import sync_session
from osfabricum.queue.backend import JobBackend
from osfabricum.settings import Settings


@pytest.mark.parametrize("complete", [True, False])
@pytest.mark.parametrize(
    ("arch", "other_arch", "profile", "board"),
    [
        ("aarch64", "x86_64", "cuttlefish-arm64-userdebug", "cuttlefish-arm64"),
        ("x86_64", "aarch64", "cuttlefish-userdebug", "cuttlefish-x86_64"),
    ],
)
def test_cuttlefish_build_uses_dedicated_worker_and_publishes_only_a_complete_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    complete: bool,
    arch: str,
    other_arch: str,
    profile: str,
    board: str,
) -> None:
    target = {"distribution": "aosp", "profile": profile, "board": board}
    db_url = f"sqlite:///{tmp_path / 'test.db'}"
    engine = make_sync_engine(db_url)
    Base.metadata.create_all(engine)
    queue_metadata.create_all(engine)
    engine.dispose()
    with sync_session(db_url) as session:
        session.add_all([Architecture(name=name) for name in ("x86_64", "aarch64")])
        session.flush()
        seed_boards_from_yaml(session)
        seed_distribution_catalog(session, distribution_name="aosp")
        session.commit()

    settings = Settings()
    settings.database.url = db_url
    settings.store.root = str(tmp_path / "store")
    client = TestClient(create_app(settings))
    plan = client.post("/v1/plan", json=target)
    assert plan.status_code == 200, plan.text
    assert plan.json()["build_errors"] == []
    assert plan.json()["required_jobs"] == [aosp.BUILD_STEP]
    assert plan.json()["arch"] == arch

    prepared = client.post("/v1/builds", json=target)
    assert prepared.status_code == 201, prepared.text
    build_id = prepared.json()["build_id"]
    queue = JobBackend(db_url)
    assert queue.claim_next(["build.run"], "generic", worker_tags=[f"arch:{arch}"]) is None
    assert (
        queue.claim_next(
            ["build.run"], "other", worker_tags=[f"arch:{other_arch}", aosp.WORKER_TAG]
        )
        is None
    )
    job = queue.claim_next(["build.run"], "aosp", worker_tags=[f"arch:{arch}", aosp.WORKER_TAG])
    assert job is not None

    monkeypatch.setenv("OSFABRICUM_AOSP_WORK_DIR", str(tmp_path / "aosp"))
    monkeypatch.setattr(aosp_builder.platform, "machine", lambda: arch)
    monkeypatch.setattr(aosp_builder.platform, "system", lambda: "Linux")
    monkeypatch.setattr(aosp_builder.shutil, "which", lambda _: "/bin/repo")

    def simulate_command(args: list[str], *_: Any, **options: Any) -> None:
        if args[:2] == ["repo", "manifest"]:
            options["output"].write(b"<manifest/>")
        if args[0] != "bash":
            return
        product = aosp.PRODUCTS[arch]
        assert aosp.lunch_target(product) in args
        dist = Path(options["env"]["DIST_DIR"])
        with zipfile.ZipFile(dist / f"{product}-img-test.zip", "w") as images:
            images.writestr("boot.img", b"fixture boot")
            if complete:
                images.writestr("system.img", b"fixture system")
        with tarfile.open(dist / "cvd-host_package.tar.gz", "w:gz") as host:
            launcher = tarfile.TarInfo("bin/launch_cvd")
            launcher.size = 4
            host.addfile(launcher, io.BytesIO(b"test"))

    monkeypatch.setattr(aosp_builder, "_command", simulate_command)
    result = orchestrator.run_queued_build(
        job.payload, db_url=db_url, store_root=settings.store.root
    )
    assert result["success"] is complete, result["error"]

    artifacts = client.get(f"/v1/builds/{build_id}/artifacts").json()
    if not complete:
        assert artifacts == []
        assert "system partition" in result["error"]
        return

    [artifact] = artifacts
    assert artifact["kind"] == "image"
    assert artifact["arch"] == arch
    assert artifact["media_type"] == "application/x-tar"
    download = client.get(f"/v1/artifacts/{artifact['id']}/download")
    assert download.status_code == 200, download.text
    assert download.headers["content-disposition"].endswith('.tar"')
    with tarfile.open(fileobj=io.BytesIO(download.content)) as bundle:
        assert bundle.getnames() == ["images.zip", "cvd-host_package.tar.gz", "manifest.xml"]
