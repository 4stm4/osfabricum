"""Build Pipeline coordinator (M18).

``run_pipeline`` is the single entry point.  It:

1. Resolves the build plan (:func:`~osfabricum.resolver.resolve_plan`).
2. Creates a :class:`~osfabricum.db.models.Build` record.
3. Executes each pipeline step in order, recording
   :class:`~osfabricum.db.models.BuildJob` rows as it goes:

   * ``kernel.build``   — if the kernel artifact is missing (M10)
   * ``rootfs.base``    — always (M15, cached by store_key)
   * ``rootfs.compose`` — always (M16, with any available packages/overlays)
   * ``image.compose``  — unless *skip_image* is ``True`` (M17)

4. Updates the ``Build.status`` to ``"success"`` or ``"failed"``.
5. Returns a :class:`PipelineResult` with artifact IDs and logs.

The pipeline uses pre-built packages when available and requires a registered
builder for every missing package selected by the plan.
"""

from __future__ import annotations

import platform
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any

from sqlalchemy import update as _sa_update

from osfabricum import aosp
from osfabricum.composer.rootfs import RootfsComposeSpec, compose_rootfs
from osfabricum.db.models import (
    Artifact,
    PackageVersion,
    ServiceEntry,
    ServiceProfile,
)
from osfabricum.db.session import sync_session
from osfabricum.firmware.fetch import fetch_all_firmware
from osfabricum.image.composer import ImageSpec, compose_image
from osfabricum.packaging import registry
from osfabricum.pipeline.log import write_build_logs
from osfabricum.pipeline.preflight import build_blockers
from osfabricum.pipeline.record import (
    create_build,
    create_build_job,
    get_build,
    log_build_event,
    update_build_job,
    update_build_status,
)
from osfabricum.resolver import resolve_plan
from osfabricum.resolver.plan import BuildPlan
from osfabricum.rootfs.builder import RootfsSpec, build_base_rootfs, fetch_upstream_rootfs
from osfabricum.settings import load_settings

# ---------------------------------------------------------------------------
# Spec & result
# ---------------------------------------------------------------------------


@dataclass
class PipelineSpec:
    """Input specification for a full pipeline run.

    Attributes
    ----------
    distribution, profile, board:
        Target triple.
    store_root:
        Artifact store root directory.
    db_url:
        SQLAlchemy database URL.
    jobs:
        Parallel ``make`` jobs for kernel compilation.
    skip_image:
        When ``True`` stop after ``rootfs.compose`` (no image assembly).
    init_system:
        Init system for the base rootfs (``"busybox"`` or ``"systemd"``).
    hostname:
        Default hostname written to ``/etc/hostname``.
    kernel_src_dir:
        Pre-extracted kernel source directory.  When provided, the HTTP
        fetch step is skipped (useful in tests).
    extra_boot_files:
        Additional ``{filename: bytes}`` to include in the boot partition.
    """

    distribution: str
    profile: str
    board: str
    store_root: Path
    db_url: str | None = None
    jobs: int = 1
    skip_image: bool = False
    init_system: str = "busybox"
    hostname: str = "osfabricum"
    kernel_src_dir: Path | None = None
    extra_boot_files: dict[str, bytes] = field(default_factory=dict)
    build_id: str | None = None
    """Use an existing Build record (created by the Build API, M29) instead of
    creating a new one. When set, the pipeline runs *that* build."""
    overrides: dict[str, Any] | None = None
    """Id-based resolver overrides (M29) applied during plan resolution."""
    record_failure: bool = True
    lease_lost: Callable[[], bool] | None = None


@dataclass
class PipelineResult:
    """Outcome of a :func:`run_pipeline` call."""

    success: bool
    build_id: str | None = None
    plan: BuildPlan | None = None
    kernel_artifact_id: str | None = None
    base_rootfs_artifact_id: str | None = None
    rootfs_artifact_id: str | None = None
    image_artifact_id: str | None = None
    steps_completed: list[str] = field(default_factory=list)
    steps_failed: list[str] = field(default_factory=list)
    error: str | None = None
    logs: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _link_package_version(
    package_version_id: str | None,
    artifact_id: str,
    db_url: str | None,
) -> None:
    """Persist artifact_id on PackageVersion so the resolver can cache it."""
    if package_version_id is None or db_url is None:
        return
    try:
        with sync_session(db_url) as session:
            session.execute(
                _sa_update(PackageVersion)
                .where(PackageVersion.id == package_version_id)
                .values(artifact_id=artifact_id)
            )
            session.commit()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Step runner helpers
# ---------------------------------------------------------------------------


def _run_step(
    build_id: str,
    step_kind: str,
    fn: Callable[[], Any],
    logs: list[str],
    db_url: str | None,
) -> Any:
    """Run *fn()*, record a BuildJob + BuildLog lines, return result or raise."""
    job_id = create_build_job(build_id, step_kind, db_url=db_url)
    log_build_event(build_id, "step.start", {"step": step_kind}, job_id=job_id, db_url=db_url)
    logs.append(f"[pipeline] step: {step_kind}")
    try:
        result = fn()
        # Persist any logs the step produced (M19)
        step_logs: list[str] = getattr(result, "logs", [])
        if step_logs:
            write_build_logs(build_id, step_logs, job_id=job_id, db_url=db_url)
        if getattr(result, "success", True) is False:
            raise RuntimeError(getattr(result, "error", None) or f"{step_kind} failed")
        update_build_job(job_id, "success", db_url=db_url)
        log_build_event(build_id, "step.done", {"step": step_kind}, job_id=job_id, db_url=db_url)
        return result
    except Exception as exc:
        update_build_job(job_id, "failed", db_url=db_url)
        log_build_event(
            build_id,
            "step.failed",
            {"step": step_kind, "error": str(exc)},
            job_id=job_id,
            db_url=db_url,
        )
        raise


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


class _BuildInterrupted(Exception):
    pass


def run_pipeline(spec: PipelineSpec) -> PipelineResult:
    """Execute the build until it finishes, fails, or is cancelled."""
    if spec.db_url is None:
        spec = replace(spec, db_url=load_settings().database.url)
    try:
        return _run_pipeline(spec)
    except _BuildInterrupted as exc:
        return PipelineResult(success=False, build_id=spec.build_id, error=str(exc))


def _run_pipeline(spec: PipelineSpec) -> PipelineResult:
    """Execute the full build pipeline for *spec*.

    Parameters
    ----------
    spec:
        The pipeline specification.

    Returns
    -------
    PipelineResult
        Result with artifact IDs and step history.
    """
    logs: list[str] = []
    build_id = spec.build_id
    steps_completed: list[str] = []
    steps_failed: list[str] = []

    def check_running() -> None:
        if spec.lease_lost is not None and spec.lease_lost():
            raise _BuildInterrupted("build job lease lost")
        if build_id is not None:
            current = get_build(build_id, db_url=spec.db_url)
            if current is None or current.status == "cancelled":
                raise _BuildInterrupted("build cancelled")

    check_running()
    # ---- 1. Resolve plan ----
    try:
        logs.append(f"[pipeline] resolving plan: {spec.distribution}/{spec.profile} → {spec.board}")
        plan = resolve_plan(
            spec.distribution,
            spec.profile,
            spec.board,
            db_url=spec.db_url,
            overrides=spec.overrides,
        )
        logs.append(f"[pipeline] resolution_hash: {plan.resolution_hash}")
        logs.append(
            f"[pipeline] missing artifacts: {len(plan.missing_artifacts)}, "
            f"required jobs: {len(plan.required_jobs)}"
        )
    except Exception as exc:
        return PipelineResult(
            success=False,
            error=f"plan resolution failed: {exc}",
            logs=logs,
        )

    # ---- 2. Build record (reuse the API-created one, or create our own) ----
    if build_id is not None:
        check_running()
        if not update_build_status(
            build_id,
            "running",
            db_url=spec.db_url,
            event=("build.start", {"plan": plan.resolution_hash}),
        ):
            raise _BuildInterrupted("build cancelled")
        logs.append(f"[pipeline] build_id (existing): {build_id}")
    elif spec.db_url is not None and plan.distribution_id and plan.profile_id and plan.board_id:
        try:
            build_id = create_build(
                distribution_id=plan.distribution_id,
                profile_id=plan.profile_id,
                board_id=plan.board_id,
                resolution_hash=plan.resolution_hash,
                db_url=spec.db_url,
            )
            log_build_event(
                build_id,
                "build.start",
                {"plan": plan.resolution_hash},
                db_url=spec.db_url,
            )
            logs.append(f"[pipeline] build_id: {build_id}")
        except Exception as exc:
            return PipelineResult(success=False, error=f"could not record build: {exc}", logs=logs)

    def _fail(msg: str, step: str | None = None) -> PipelineResult:
        if step:
            steps_failed.append(step)
        if build_id is not None and spec.record_failure:
            try:
                update_build_status(
                    build_id, "failed", db_url=spec.db_url, event=("build.failed", {"error": msg})
                )
            except Exception:
                pass
        return PipelineResult(
            success=False,
            build_id=build_id,
            plan=plan,
            steps_completed=steps_completed,
            steps_failed=steps_failed,
            error=msg,
            logs=logs,
        )

    def _publish(artifact_ids: list[str]) -> None:
        check_running()
        if build_id is not None and not update_build_status(
            build_id,
            "success",
            db_url=spec.db_url,
            event=("build.success", {}),
            produced_artifact_ids=artifact_ids,
        ):
            raise _BuildInterrupted("build cancelled")

    check_running()
    blockers = build_blockers(
        plan, skip_image=spec.skip_image, has_boot_image=bool(spec.extra_boot_files.get("Image"))
    )
    if blockers:
        return _fail("; ".join(blocker.message for blocker in blockers))

    if plan.boot_scheme == aosp.BOOT_SCHEME:
        from osfabricum.aosp.build import build_cuttlefish  # noqa: PLC0415
        from osfabricum.aosp.repack import repack_cuttlefish  # noqa: PLC0415

        if build_id is None:
            return _fail("could not record the AOSP build")
        repack = aosp.REPACK_STEP in plan.required_jobs
        step = aosp.REPACK_STEP if repack else aosp.BUILD_STEP
        try:
            result = _run_step(
                build_id,
                step,
                partial(
                    repack_cuttlefish if repack else build_cuttlefish,
                    build_id=build_id,
                    arch=plan.arch,
                    variant=plan.profile_inputs.get("aosp_variant"),
                    jobs=spec.jobs,
                    store_root=spec.store_root,
                    db_url=spec.db_url,
                    check_running=check_running,
                ),
                logs,
                spec.db_url,
            )
        except _BuildInterrupted:
            raise
        except Exception as exc:
            return _fail(str(exc), step)
        if result.artifact_id is None:
            return _fail("AOSP build produced no Cuttlefish image", step)
        _publish([result.artifact_id])
        return PipelineResult(
            success=True,
            build_id=build_id,
            plan=plan,
            image_artifact_id=result.artifact_id,
            steps_completed=[step],
            logs=logs,
        )

    # ---- 3. Toolchain fetch + extract (if kernel build is needed) ----
    toolchain_root: Path | None = None
    _host_machine = platform.machine()
    _arch_aliases: dict[str, str] = {"aarch64": "arm64", "arm64": "aarch64"}
    _target_arch = plan.toolchain.arch if plan.toolchain is not None else ""
    _native_build = _host_machine == _target_arch or _host_machine == _arch_aliases.get(
        _target_arch, ""
    )
    if (
        plan.kernel is not None
        and plan.kernel.artifact_id is None
        and plan.toolchain is not None
        and not _native_build
    ):
        logs.append(f"[pipeline] toolchain missing — fetching {plan.toolchain.name}")

        def _toolchain_step() -> Any:
            from osfabricum.toolchain.fetch import fetch_and_extract_toolchain  # noqa: PLC0415

            class _R:
                logs: list[str] = []

            r = _R()
            nonlocal toolchain_root
            toolchain_root = fetch_and_extract_toolchain(
                plan.toolchain.name,  # type: ignore[union-attr]
                spec.store_root,
                db_url=spec.db_url,
            )
            logs.append(f"[pipeline] toolchain root: {toolchain_root}")
            return r

        if build_id is not None:
            try:
                _run_step(build_id, "toolchain.fetch", _toolchain_step, logs, spec.db_url)
            except Exception as exc:
                return _fail(f"toolchain fetch failed: {exc}", "toolchain.fetch")
        else:
            from osfabricum.toolchain.fetch import fetch_and_extract_toolchain  # noqa: PLC0415

            toolchain_root = fetch_and_extract_toolchain(
                plan.toolchain.name,
                spec.store_root,
                db_url=spec.db_url,
            )
    elif plan.kernel is not None and plan.kernel.artifact_id is None:
        if _native_build and plan.toolchain is not None:
            logs.append(
                f"[pipeline] native build ({_host_machine}→{_target_arch}) — "
                "skipping toolchain fetch, using host gcc"
            )
        else:
            logs.append("[pipeline] no toolchain in plan — kernel build will use host PATH")

    check_running()
    # ---- 4. Kernel build (if missing) ----
    kernel_artifact_id: str | None = None
    kernel_modules_artifact_id: str | None = None
    kernel_dtb_artifact_ids: list[str] = []
    if plan.kernel is not None:
        if plan.kernel.artifact_id:
            kernel_artifact_id = plan.kernel.artifact_id
            logs.append(f"[pipeline] kernel cached: {plan.kernel.name}")
            if spec.db_url is not None:
                from sqlalchemy import select as _sel  # noqa: PLC0415

                with sync_session(spec.db_url) as _s:
                    _kart = _s.scalar(_sel(Artifact).where(Artifact.id == kernel_artifact_id))
                    if _kart is not None and _kart.store_key.endswith("/image"):
                        _pfx = _kart.store_key[: -len("/image")]
                        _dtb_arts = _s.scalars(
                            _sel(Artifact).where(Artifact.store_key.like(f"{_pfx}/dtb/%"))
                        ).all()
                        kernel_dtb_artifact_ids = [a.id for a in _dtb_arts]
                        _modules = _s.scalar(
                            _sel(Artifact).where(Artifact.store_key == f"{_pfx}/modules")
                        )
                        kernel_modules_artifact_id = _modules.id if _modules else None
                        logs.append(
                            f"[pipeline] kernel cached DTBs: {len(kernel_dtb_artifact_ids)}"
                        )
        else:
            logs.append(f"[pipeline] kernel missing — building {plan.kernel.name}")

            def _kernel_step() -> Any:
                from osfabricum.kernel.build import build_kernel as _bk  # noqa: PLC0415

                return _bk(
                    plan.kernel.name,  # type: ignore[union-attr]
                    store_root=spec.store_root,
                    db_url=spec.db_url,
                    jobs=spec.jobs,
                    src_dir=spec.kernel_src_dir,
                    toolchain_root=toolchain_root,
                    board_name=spec.board,
                )

            if build_id is not None:
                try:
                    kr = _run_step(build_id, "kernel.build", _kernel_step, logs, spec.db_url)
                    if kr.success:
                        kernel_artifact_id = kr.image_artifact_id
                        kernel_modules_artifact_id = kr.modules_artifact_id
                        kernel_dtb_artifact_ids = list(kr.dtb_artifact_ids or [])
                        steps_completed.append("kernel.build")
                        logs.append(f"[pipeline] kernel built: {kernel_artifact_id}")
                    else:
                        return _fail(f"kernel build failed: {kr.error}", "kernel.build")
                except Exception as exc:
                    return _fail(f"kernel build raised: {exc}", "kernel.build")
            else:
                # No DB — run directly
                from osfabricum.kernel.build import build_kernel as _bk  # noqa: PLC0415

                kr = _bk(
                    plan.kernel.name,
                    store_root=spec.store_root,
                    db_url=spec.db_url,
                    jobs=spec.jobs,
                    src_dir=spec.kernel_src_dir,
                    toolchain_root=toolchain_root,
                    board_name=spec.board,
                )
                if kr.success:
                    kernel_artifact_id = kr.image_artifact_id
                    kernel_modules_artifact_id = kr.modules_artifact_id
                    kernel_dtb_artifact_ids = list(kr.dtb_artifact_ids or [])
                    steps_completed.append("kernel.build")
                else:
                    return _fail(f"kernel build failed: {kr.error}", "kernel.build")

    # ---- 4. Build missing packages ----
    package_artifact_ids: list[str] = []
    for pkg in plan.packages:
        if pkg.artifact_id is not None:
            package_artifact_ids.append(pkg.artifact_id)
            continue
        builder = registry.get(pkg.name)
        if builder is None:
            return _fail(f"no builder registered for {pkg.name}", f"package.build:{pkg.name}")
        check_running()
        logs.append(f"[pipeline] building {pkg.name} ({pkg.arch})…")
        build_package = partial(
            builder,
            arch=pkg.arch,
            store_root=spec.store_root,
            db_url=spec.db_url,
            jobs=spec.jobs,
        )
        step_name = f"package.build:{pkg.name}"
        try:
            result = (
                _run_step(build_id, step_name, build_package, logs, spec.db_url)
                if build_id is not None
                else build_package()
            )
        except Exception as exc:
            return _fail(f"{pkg.name} build failed: {exc}", step_name)
        for line in result.logs:
            logs.append(line)
        if result.success and result.artifact_id:
            package_artifact_ids.append(result.artifact_id)
            _link_package_version(pkg.package_version_id, result.artifact_id, spec.db_url)
            logs.append(f"[pipeline] {pkg.name} built: {result.artifact_id[:8]}")
        else:
            return _fail(f"{pkg.name} build failed: {result.error}", step_name)

    check_running()
    # ---- 5. Collect firmware (fetch missing ones from URL in metadata_json) ----
    firmware_artifact_ids = [fw.artifact_id for fw in plan.firmware if fw.artifact_id is not None]
    missing_fw = [fw for fw in plan.firmware if fw.artifact_id is None]
    if not spec.skip_image and missing_fw:
        # Try to fetch firmware registered for this board (with URL in metadata_json)
        try:
            fetched = fetch_all_firmware(
                board_name=spec.board,
                store_root=spec.store_root,
                db_url=spec.db_url,
            )
            for fb in fetched:
                if fb.artifact_id and fb.artifact_id not in firmware_artifact_ids:
                    firmware_artifact_ids.append(fb.artifact_id)
                    logs.append(f"[pipeline] firmware fetched: {fb.filename}")
        except Exception as exc:
            logs.append(f"[pipeline] WARNING: firmware fetch failed: {exc}")

    overlay_artifact_ids = [ov.artifact_id for ov in plan.overlays if ov.artifact_id is not None]

    check_running()
    # ---- 6. Base rootfs ----
    base_rootfs_artifact_id: str | None = None
    rootfs_spec = RootfsSpec(
        arch=plan.arch,
        distribution=spec.distribution,
        profile=spec.profile,
        board=spec.board,
        init_system=spec.init_system,
        hostname=(
            plan.profile_inputs.get("hostname", spec.hostname)
            if spec.hostname == "osfabricum"
            else spec.hostname
        ),
        build_id=build_id,
    )

    def _base_rootfs_step() -> Any:
        if plan.upstream_rootfs_url:
            logs.append(f"[pipeline] upstream rootfs URL: {plan.upstream_rootfs_url}")
            return fetch_upstream_rootfs(
                plan.upstream_rootfs_url,
                store_root=spec.store_root,
                store_key=rootfs_spec.store_key().replace("base.tar.gz", "upstream.tar.gz"),
                arch=plan.arch,
                name=f"{spec.distribution}-{spec.board}-upstream",
                db_url=spec.db_url,
            )
        return build_base_rootfs(rootfs_spec, store_root=spec.store_root, db_url=spec.db_url)

    step_name = "rootfs.base"
    if build_id is not None:
        try:
            br = _run_step(build_id, step_name, _base_rootfs_step, logs, spec.db_url)
            if br.success:
                base_rootfs_artifact_id = br.artifact_id
                steps_completed.append(step_name)
            else:
                return _fail(f"base rootfs failed: {br.error}", step_name)
        except Exception as exc:
            return _fail(f"base rootfs raised: {exc}", step_name)
    else:
        br = _base_rootfs_step()
        if br.success:
            base_rootfs_artifact_id = br.artifact_id
            steps_completed.append(step_name)
        else:
            return _fail(f"base rootfs failed: {br.error}", step_name)

    logs.append(f"[pipeline] base rootfs: {base_rootfs_artifact_id}")

    check_running()
    # ---- 7. Rootfs compose ----
    # Resolve disabled services from the distribution's service profile.
    _disabled_services: list[str] = []
    if spec.db_url is not None and plan.distribution_id is not None:
        from sqlalchemy import select as _sel  # noqa: PLC0415

        with sync_session(spec.db_url) as _ss:
            _sp = _ss.scalar(
                _sel(ServiceProfile).where(ServiceProfile.distribution_id == plan.distribution_id)
            )
            if _sp is not None:
                _disabled_entries = _ss.scalars(
                    _sel(ServiceEntry).where(
                        ServiceEntry.profile_id == _sp.id,
                        ServiceEntry.is_enabled == False,  # noqa: E712
                    )
                ).all()
                _disabled_services = [e.name for e in _disabled_entries]
        if _disabled_services:
            logs.append(f"[pipeline] disabled services: {_disabled_services}")

    rootfs_artifact_id: str | None = None
    compose_spec = RootfsComposeSpec(
        distribution=spec.distribution,
        profile=spec.profile,
        board=spec.board,
        arch=plan.arch,
        base_artifact_id=base_rootfs_artifact_id,
        package_artifact_ids=package_artifact_ids,
        overlay_artifact_ids=overlay_artifact_ids,
        init_system=spec.init_system,
        distribution_id=plan.distribution_id,
        disabled_services=_disabled_services,
        build_id=build_id,
        kernel_modules_artifact_id=(
            kernel_modules_artifact_id
            if spec.distribution == "tinydesk" and spec.board == "rpi-zero-2w"
            else None
        ),
    )

    def _compose_rootfs_step() -> Any:
        return compose_rootfs(compose_spec, store_root=spec.store_root, db_url=spec.db_url)

    step_name = "rootfs.compose"
    if build_id is not None:
        try:
            cr = _run_step(build_id, step_name, _compose_rootfs_step, logs, spec.db_url)
            if cr.success:
                rootfs_artifact_id = cr.artifact_id
                steps_completed.append(step_name)
            else:
                return _fail(f"rootfs compose failed: {cr.error}", step_name)
        except Exception as exc:
            return _fail(f"rootfs compose raised: {exc}", step_name)
    else:
        cr = _compose_rootfs_step()
        if cr.success:
            rootfs_artifact_id = cr.artifact_id
            steps_completed.append(step_name)
        else:
            return _fail(f"rootfs compose failed: {cr.error}", step_name)

    logs.append(f"[pipeline] composed rootfs: {rootfs_artifact_id}")

    check_running()
    # ---- 8. Image compose ----
    image_artifact_id: str | None = None
    if not spec.skip_image:
        image_settings = plan.profile_inputs.get("image", {})
        if not isinstance(image_settings, dict):
            return _fail("profile image settings must be an object", "image.compose")
        _config_extra: dict[str, str] = {}
        _cmdline_extra: list[str] = []
        if spec.board == "rpi-zero-2w":
            # hdmi_safe=1 forces 640x480@60Hz with signal boost — guaranteed to produce
            # HDMI output on any display.  Replaces explicit mode/framebuffer settings.
            _config_extra["hdmi_safe"] = "1"
            if spec.distribution == "tinydesk":
                _config_extra["dtparam"] = "audio=on"
                _config_extra["hdmi_drive"] = "2"
            # fbcon=map:0 explicitly binds fb0 to all VT consoles instead of relying
            # on console=tty1 (which can race against late framebuffer init).
            _cmdline_extra = ["fbcon=map:0"]
            _vt_console: str | None = None
        else:
            _vt_console = "tty1"

        image_spec = ImageSpec(
            distribution=spec.distribution,
            profile=spec.profile,
            board=spec.board,
            arch=plan.arch,
            rootfs_artifact_id=rootfs_artifact_id,
            kernel_artifact_id=kernel_artifact_id,
            firmware_artifact_ids=firmware_artifact_ids,
            dtb_artifact_ids=kernel_dtb_artifact_ids,
            extra_boot_files=spec.extra_boot_files,
            boot_size_mb=image_settings.get("boot_size_mb", 96),
            rootfs_size_mb=512,
            use_initramfs=True,
            config_extra=_config_extra,
            cmdline_extra=_cmdline_extra,
            vt_console=image_settings.get("vt_console", _vt_console),
            console=image_settings.get("console", "serial0,115200"),
            build_id=build_id,
            required_boot_files=tuple(
                sorted(
                    {
                        "Image",
                        "initramfs.gz",
                        "bootcode.bin",
                        "start.elf",
                        "fixup.dat",
                        *(
                            fw.filename
                            for fw in plan.firmware
                            if fw.required and fw.placement == "boot"
                        ),
                    }
                )
            ),
            state_size_mb=(
                16 if spec.distribution == "tinydesk" and spec.board == "rpi-zero-2w" else 0
            ),
        )

        def _compose_image_step() -> Any:
            return compose_image(image_spec, store_root=spec.store_root, db_url=spec.db_url)

        step_name = "image.compose"
        if build_id is not None:
            try:
                ir = _run_step(build_id, step_name, _compose_image_step, logs, spec.db_url)
                if ir.success:
                    image_artifact_id = ir.artifact_id
                    steps_completed.append(step_name)
                else:
                    return _fail(f"image compose failed: {ir.error}", step_name)
            except Exception as exc:
                return _fail(f"image compose raised: {exc}", step_name)
        else:
            ir = _compose_image_step()
            if ir.success:
                image_artifact_id = ir.artifact_id
                steps_completed.append(step_name)
            else:
                return _fail(f"image compose failed: {ir.error}", step_name)

        logs.append(f"[pipeline] image: {image_artifact_id}")

    # ---- 9. Finish the build and link its outputs in the same transaction ----
    _publish(
        [
            artifact_id
            for artifact_id in (
                kernel_artifact_id,
                kernel_modules_artifact_id,
                *kernel_dtb_artifact_ids,
                base_rootfs_artifact_id,
                rootfs_artifact_id,
                image_artifact_id,
            )
            if artifact_id is not None
        ]
    )

    logs.append(f"[pipeline] DONE — steps: {steps_completed}")

    return PipelineResult(
        success=True,
        build_id=build_id,
        plan=plan,
        kernel_artifact_id=kernel_artifact_id,
        base_rootfs_artifact_id=base_rootfs_artifact_id,
        rootfs_artifact_id=rootfs_artifact_id,
        image_artifact_id=image_artifact_id,
        steps_completed=steps_completed,
        logs=logs,
    )
