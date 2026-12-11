import threading
from pathlib import Path

import pytest
from pyjobkit.backends.sql.schema import metadata as queue_metadata
from sqlalchemy import create_engine, select

from apps.worker.main import run_worker
from osfabricum.db.models import Base, Worker
from osfabricum.db.session import sync_session
from osfabricum.queue.backend import JobBackend, JobView
from osfabricum.queue.worker import WorkerLoop


def test_worker_logs_waiting_for_jobs(capsys) -> None:
    stop = threading.Event()
    stop.set()  # exit the idle loop immediately
    run_worker(worker_id="worker-test", kinds="package.build,source.fetch", stop=stop)
    out = capsys.readouterr().out
    assert "waiting for jobs" in out
    assert "worker-test" in out


def test_worker_defaults_process_build_for_host_arch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite:///{tmp_path / 'worker.db'}"
    config = tmp_path / "worker.toml"
    config.write_text(f'[database]\nurl = "{url}"\n')
    monkeypatch.delenv("OSFABRICUM_DB_URL", raising=False)
    monkeypatch.setattr("osfabricum.queue.worker.platform.machine", lambda: "arm64")
    monkeypatch.setattr("apps.worker.main.signal.signal", lambda *_: None)
    engine = create_engine(url)
    try:
        Base.metadata.create_all(engine)
        queue_metadata.create_all(engine)
    finally:
        engine.dispose()
    backend = JobBackend(url)
    backend.enqueue("build.run", required_tags=["arch:aarch64"])
    stop = threading.Event()
    timer = threading.Timer(4, stop.set)

    def handle(job: JobView) -> None:
        stop.set()

    def register(loop: WorkerLoop, **_: object) -> None:
        loop.register("build.run", handle)

    monkeypatch.setattr("osfabricum.orchestrator.register_build_handler", register)
    timer.start()
    try:
        run_worker(config=config, worker_id="worker-test", stop=stop, poll_interval_s=0.05)
    finally:
        timer.cancel()

    assert backend.status_counts() == {"success": 1}
    with sync_session(url) as session:
        worker = session.scalar(select(Worker).where(Worker.hostname == "worker-test"))
        assert worker is not None
        assert worker.tags_json == ["arch:aarch64"]
