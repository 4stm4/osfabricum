"""Build dispatch (M29): create builds, queue them, execute on a worker.

``create_build`` resolves the plan, creates a ``Build`` row (status ``queued``),
records the request + plan as events, and enqueues a ``build.run`` job onto the
pyjobkit queue. A worker with the registered handler claims it and runs the
pipeline via :func:`run_queued_build` — so the build executes off the
in-process path, asynchronously (G-03).
"""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import update

from osfabricum import aosp
from osfabricum.db.models import Build, BuildEvent, Distribution, Profile
from osfabricum.db.session import sync_session
from osfabricum.orchestrator.plan import resolve_override_ids, resolve_plan_request
from osfabricum.pipeline.coordinator import PipelineSpec, run_pipeline
from osfabricum.pipeline.record import (
    get_build,
    list_build_events,
    update_build_status,
)
from osfabricum.queue.backend import OSF_RETRY_POLICY_KEY, JobView, enqueue_in_transaction
from osfabricum.queue.worker import WorkerLoop

BUILD_JOB_KIND = "build.run"
REPACK_JOB_KIND = "build.aosp-repack"

_DEFAULT_STORE_ROOT = "/var/lib/osfabricum/store"


def create_build(
    *,
    distribution: str,
    profile: str,
    board: str,
    store_root: str | None = None,
    overrides: dict[str, Any] | None = None,
    db_url: str | None = None,
    enqueue: bool = True,
) -> dict[str, Any]:
    """Resolve, create a queued Build, record the plan, and enqueue ``build.run``."""
    plan = resolve_plan_request(
        distribution=distribution,
        profile=profile,
        board=board,
        overrides=overrides,
        db_url=db_url,
    )
    if plan["build_errors"]:
        raise ValueError(". ".join(plan["build_errors"]))

    request = {
        "distribution": distribution,
        "profile": profile,
        "board": board,
        "overrides": overrides,
        "store_root": store_root,
    }
    repack = aosp.REPACK_STEP in plan["required_jobs"]
    worker_tags = [f"arch:{plan['arch']}"]
    if plan["boot_scheme"] == aosp.BOOT_SCHEME:
        worker_tags.append(aosp.REPACK_WORKER_TAG if repack else aosp.WORKER_TAG)
    plan_event = {
        "resolution_hash": plan["resolution_hash"],
        "required_jobs": plan["required_jobs"],
        "missing_artifacts": plan["missing_artifacts"],
        "required_worker_tags": worker_tags,
    }
    job_id: str | None = None
    with sync_session(db_url) as session:
        build = Build(
            distribution_id=plan["distribution_id"],
            profile_id=plan["profile_id"],
            board_id=plan["board_id"],
            resolution_hash=plan["resolution_hash"],
            status="queued",
        )
        session.add(build)
        session.flush()
        build_id = build.id
        session.add_all(
            [
                BuildEvent(build_id=build_id, event_type="build.request", payload_json=request),
                BuildEvent(build_id=build_id, event_type="build.plan", payload_json=plan_event),
            ]
        )
        if enqueue:
            job_id = enqueue_in_transaction(
                session,
                REPACK_JOB_KIND if repack else BUILD_JOB_KIND,
                {"build_id": build_id, **request},
                required_tags=worker_tags,
            )
            session.add(
                BuildEvent(
                    build_id=build_id, event_type="build.queued", payload_json={"job_id": job_id}
                )
            )
        session.commit()

    return {
        "build_id": build_id,
        "status": "queued",
        "resolution_hash": plan["resolution_hash"],
        "arch": plan["arch"],
        "required_jobs": plan["required_jobs"],
        "job_id": job_id,
    }


def cancel_build(build_id: str, *, db_url: str | None = None) -> str | None:
    """Cancel a build and its queued or leased work together."""
    from pyjobkit.backends.sql.schema import JobTasks

    now = datetime.now(UTC)
    with sync_session(db_url) as session:
        changed = session.execute(
            update(Build)
            .where(Build.id == build_id, Build.status.in_(("queued", "running")))
            .values(status="cancelled", updated_at=now.replace(tzinfo=None))
        )
        if changed.rowcount != 1:  # type: ignore[attr-defined]
            current = session.get(Build, build_id)
            return current.status if current is not None else None

        session.execute(
            update(JobTasks)
            .where(
                JobTasks.c.kind.in_((BUILD_JOB_KIND, REPACK_JOB_KIND)),
                JobTasks.c.status.in_(("queued", "running")),
                JobTasks.c.payload["build_id"].as_string() == build_id,
            )
            .values(
                status="cancelled",
                cancel_requested=True,
                finished_at=now,
                leased_by=None,
                lease_until=None,
                version=JobTasks.c.version + 1,
            )
        )
        session.add(BuildEvent(build_id=build_id, event_type="build.cancelled", payload_json={}))
        session.commit()
        return "cancelled"


def run_queued_build(
    payload: dict[str, Any],
    *,
    db_url: str | None = None,
    store_root: str | None = None,
    retry_on_failure: bool = False,
    lease_lost: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Run a queued build and persist failures, including failures before planning."""
    build_id = payload["build_id"]

    def record_failure(error: str) -> None:
        if lease_lost is not None and lease_lost():
            return
        status = "queued" if retry_on_failure else "failed"
        event = "build.retry" if retry_on_failure else "build.failed"
        update_build_status(build_id, status, db_url=db_url, event=(event, {"error": error}))

    try:
        root = Path(payload.get("store_root") or store_root or _DEFAULT_STORE_ROOT)
        id_overrides = resolve_override_ids(
            payload.get("overrides"), payload["distribution"], db_url
        )
        spec = PipelineSpec(
            distribution=payload["distribution"],
            profile=payload["profile"],
            board=payload["board"],
            store_root=root,
            db_url=db_url,
            build_id=build_id,
            overrides=id_overrides or None,
            jobs=os.cpu_count() or 1,
            record_failure=False,
            lease_lost=lease_lost,
        )
        result = run_pipeline(spec)
    except Exception as exc:
        record_failure(str(exc))
        raise

    if not result.success:
        record_failure(result.error or "pipeline failed")

    return {
        "build_id": build_id,
        "success": result.success,
        "image_artifact_id": result.image_artifact_id,
        "error": result.error,
    }


def register_build_handler(
    loop: WorkerLoop, *, db_url: str | None = None, store_root: str | None = None
) -> None:
    """Register the build handlers on the worker loop."""

    def _handler(job: JobView) -> None:
        retry = job.attempt < job.max_attempts and job.payload.get(OSF_RETRY_POLICY_KEY) != "manual"
        result = run_queued_build(
            job.payload,
            db_url=db_url,
            store_root=store_root,
            retry_on_failure=retry,
            lease_lost=job.lease_lost.is_set,
        )
        if not result["success"]:
            raise RuntimeError(result["error"] or "pipeline failed")

    loop.register(BUILD_JOB_KIND, _handler)
    loop.register(REPACK_JOB_KIND, _handler)


def _latest_request(build_id: str, db_url: str | None) -> dict[str, Any]:
    for event in reversed(list_build_events(build_id, db_url=db_url)):
        if event.event_type == "build.request":
            return dict(event.payload_json or {})
    raise ValueError(f"no build.request recorded for build {build_id!r}")


def rebuild(build_id: str, *, db_url: str | None = None, enqueue: bool = True) -> dict[str, Any]:
    """Create a new build from a previous build's recorded request."""
    req = _latest_request(build_id, db_url)
    return create_build(
        distribution=req["distribution"],
        profile=req["profile"],
        board=req["board"],
        store_root=req.get("store_root"),
        overrides=req.get("overrides"),
        db_url=db_url,
        enqueue=enqueue,
    )


def clone_build_as_profile(
    build_id: str, new_profile_name: str, *, db_url: str | None = None
) -> dict[str, Any]:
    """Capture a build's (distribution, profile) as a new profile."""
    from osfabricum import profile as profile_service  # noqa: PLC0415

    build = get_build(build_id, db_url=db_url)
    if build is None:
        raise ValueError(f"build not found: {build_id!r}")
    with sync_session(db_url) as s:
        dist = s.get(Distribution, build.distribution_id)
        prof = s.get(Profile, build.profile_id)
        dist_name = dist.name if dist is not None else None
        prof_name = prof.name if prof is not None else None
    if not dist_name or not prof_name:
        raise ValueError("build is missing its distribution/profile")
    return profile_service.clone_profile(dist_name, prof_name, new_profile_name, db_url=db_url)


def prefetch_report(
    *,
    distribution: str,
    profile: str,
    board: str,
    overrides: dict[str, Any] | None = None,
    db_url: str | None = None,
) -> dict[str, Any]:
    """Resolve a plan and report what would need fetching/building (no build)."""
    plan = resolve_plan_request(
        distribution=distribution,
        profile=profile,
        board=board,
        overrides=overrides,
        db_url=db_url,
    )
    prefetch_kinds = ("source.fetch", "toolchain.fetch", "package.build", "kernel.build")
    return {
        "resolution_hash": plan["resolution_hash"],
        "missing_artifacts": plan["missing_artifacts"],
        "toolchain": (plan["toolchain"] or {}).get("name"),
        "kernel": (plan["kernel"] or {}).get("name"),
        "fetch_jobs": [j for j in plan["required_jobs"] if j.startswith(prefetch_kinds)],
    }
