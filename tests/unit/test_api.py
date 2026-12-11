from pathlib import Path

from fastapi.testclient import TestClient
from pyjobkit.backends.sql.schema import metadata as queue_metadata
from sqlalchemy import create_engine

from apps.api.app import create_app
from osfabricum.db.models import Base
from osfabricum.settings import Settings


def _client() -> TestClient:
    return TestClient(create_app())


def test_healthz_ok() -> None:
    resp = _client().get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_readyz_requires_app_and_queue_schema(tmp_path: Path) -> None:
    db_url = f"sqlite:///{tmp_path / 'ready.db'}"
    engine = create_engine(db_url)
    try:
        client = TestClient(create_app(Settings(database={"url": db_url})))
        empty = client.get("/readyz")
        assert empty.status_code == 503
        assert empty.json()["checks"] == {"db": "error", "queue": "error"}

        queue_metadata.create_all(engine)
        queue_only = client.get("/readyz")
        assert queue_only.status_code == 503
        assert queue_only.json()["checks"] == {"db": "error", "queue": "ok"}

        Base.metadata.create_all(engine)
        ready = client.get("/readyz")
        assert ready.status_code == 200
        assert ready.json() == {"status": "ok", "checks": {"db": "ok", "queue": "ok"}}
    finally:
        engine.dispose()


def test_metrics_prometheus_text() -> None:
    resp = _client().get("/metrics")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    assert "osf_build_info" in resp.text
