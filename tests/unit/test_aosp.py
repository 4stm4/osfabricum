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
from osfabricum.aosp import repack as aosp_repacker
from osfabricum.db.engine import make_sync_engine
from osfabricum.db.models import Architecture, Base
from osfabricum.db.seed_data import seed_boards_from_yaml, seed_distribution_catalog
from osfabricum.db.session import sync_session
from osfabricum.queue.backend import JobBackend
from osfabricum.settings import Settings


@pytest.mark.parametrize("complete", [True, False])
@pytest.mark.parametrize(
    ("arch", "other_arch", "profile", "board", "product"),
    [
        (
            "aarch64",
            "x86_64",
            "cuttlefish-arm64-userdebug",
            "cuttlefish-arm64",
            "aosp_cf_arm64_phone_pgagnostic",
        ),
        (
            "aarch64",
            "x86_64",
            "cuttlefish-arm64-lite-userdebug",
            "cuttlefish-arm64",
            "osfabricum_cf_arm64_lite",
        ),
        (
            "aarch64",
            "x86_64",
            "cuttlefish-arm64-lite-repack",
            "cuttlefish-arm64",
            "repack",
        ),
        (
            "x86_64",
            "aarch64",
            "cuttlefish-userdebug",
            "cuttlefish-x86_64",
            "aosp_cf_x86_64_only_phone",
        ),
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
    product: str,
) -> None:
    repack = product == "repack"
    worker_tag = "build:aosp-repack" if repack else "build:aosp"
    kind = "build.aosp-repack" if repack else "build.run"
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
    assert plan.json()["required_jobs"] == ["aosp.repack" if repack else "aosp.build"]
    assert plan.json()["arch"] == arch

    prepared = client.post("/v1/builds", json=target)
    assert prepared.status_code == 201, prepared.text
    build_id = prepared.json()["build_id"]
    queue = JobBackend(db_url)
    assert queue.claim_next([kind], "generic", worker_tags=[f"arch:{arch}"]) is None
    assert queue.claim_next([kind], "other", worker_tags=[f"arch:{other_arch}", worker_tag]) is None
    wrong_tag = "build:aosp" if repack else "build:aosp-repack"
    assert queue.claim_next([kind], "other", worker_tags=[f"arch:{arch}", wrong_tag]) is None
    other_kind = "build.run" if repack else "build.aosp-repack"
    assert queue.claim_next([other_kind], "other", worker_tags=[f"arch:{arch}", worker_tag]) is None
    job = queue.claim_next([kind], "aosp", worker_tags=[f"arch:{arch}", worker_tag])
    assert job is not None

    monkeypatch.setenv("OSFABRICUM_AOSP_WORK_DIR", str(tmp_path / "aosp"))
    monkeypatch.setenv("OSFABRICUM_AOSP_REPACK_INPUT_DIR", str(tmp_path / "repack"))
    monkeypatch.setattr(aosp_builder.platform, "machine", lambda: arch)
    monkeypatch.setattr(aosp_builder.platform, "system", lambda: "Linux")
    monkeypatch.setattr(aosp_builder.shutil, "which", lambda _: "/bin/repo")

    def simulate_command(args: list[str], checkout: Path, *_: Any, **options: Any) -> None:
        if args[:2] == ["repo", "manifest"]:
            options["output"].write(b"<manifest/>")
        if args[0] != "bash":
            return
        assert aosp.lunch_target(product) in args
        out = Path(options["env"]["OUT_DIR"])
        recipe = checkout / "device" / "osfabricum" / "cuttlefish_lite"
        if product == aosp.LITE_PRODUCT:
            assert out == checkout / "out-lite"
            assert product + ".mk" in (recipe / "AndroidProducts.mk").read_text()
            assert (
                "vsoc_arm64_pgagnostic/phone/aosp_cf.mk" in (recipe / f"{product}.mk").read_text()
            )
            overrides = (recipe / "Android.bp").read_text().partition("overrides: [")[2]
            assert set(overrides.split('"')[1::2]) == {
                "Calendar",
                "Camera2",
                "DeskClock",
                "DeviceAsWebcam",
                "Gallery2",
                "Music",
                "PrintSpooler",
            }
        else:
            assert out == checkout / "out"
            assert not recipe.exists()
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

    def simulate_repack(inputs: Path, work: Path, *_: Any) -> Path:
        assert inputs == tmp_path / "repack"
        if not complete:
            raise ValueError("Cannot pack the system partition")
        path = work / "cuttlefish-arm64-lite-repack.zip"
        with zipfile.ZipFile(path, "w") as images:
            images.writestr("super.img", b"repacked system")
        return path

    if repack:
        monkeypatch.setattr(aosp_repacker, "_repack", simulate_repack)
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
    assert artifact["media_type"] == ("application/zip" if repack else "application/x-tar")
    download = client.get(f"/v1/artifacts/{artifact['id']}/download")
    assert download.status_code == 200, download.text
    if repack:
        assert download.headers["content-disposition"].endswith('.zip"')
        with zipfile.ZipFile(io.BytesIO(download.content)) as images:
            assert images.read("super.img") == b"repacked system"
        return
    assert download.headers["content-disposition"].endswith('.tar"')
    with tarfile.open(fileobj=io.BytesIO(download.content)) as bundle:
        assert bundle.getnames() == ["images.zip", "cvd-host_package.tar.gz", "manifest.xml"]
