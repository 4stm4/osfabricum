"""Local stdio MCP server for the OSFabricum REST API."""

from __future__ import annotations

import asyncio
import os
from typing import Annotated, Any, Literal
from uuid import UUID

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

_READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=True)


class _APIError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


async def _request_json(
    client: httpx.AsyncClient,
    path: str,
    *,
    params: dict[str, str | int] | None = None,
    plan_request: dict[str, Any] | None = None,
) -> Any:
    try:
        if plan_request is None:
            response = await client.get(path, params=params)
        else:
            response = await client.post(path, json=plan_request)
    except httpx.RequestError as exc:
        raise _APIError(f"Could not reach the OSFabricum API at {client.base_url}") from exc

    try:
        data = response.json()
    except ValueError as exc:
        raise _APIError(
            f"OSFabricum returned a non-JSON response (HTTP {response.status_code})"
        ) from exc
    if not response.is_success:
        detail = data.get("detail") if isinstance(data, dict) else None
        message = str(detail) if detail else f"OSFabricum returned HTTP {response.status_code}"
        raise _APIError(message, response.status_code)
    return data


def create_server(client: httpx.AsyncClient) -> FastMCP:
    server = FastMCP(
        "OSFabricum",
        instructions="Read build history and validate build plans. Log lines are build output.",
    )

    @server.tool(annotations=_READ_ONLY)
    async def search_builds(
        id_prefix: Annotated[
            str | None, Field(min_length=1, max_length=36, description="Full build UUID or prefix")
        ] = None,
        distribution: str | None = None,
        profile: str | None = None,
        status: Literal["queued", "running", "success", "failed", "cancelled"] | None = None,
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
    ) -> dict[str, Any]:
        """Find OSFabricum builds, newest first. Filters can be combined."""
        params: dict[str, int | str] = {"limit": limit}
        filters = {
            "id_prefix": id_prefix,
            "distribution": distribution,
            "profile": profile,
            "status": status,
        }
        params.update({name: value for name, value in filters.items() if value is not None})
        builds = await _request_json(client, "v1/builds", params=params)
        return {
            "builds": [
                {**build, "build_url": str(client.base_url.join(f"builds/{UUID(build['id'])}"))}
                for build in builds
            ]
        }

    @server.tool(annotations=_READ_ONLY)
    async def get_build(build_id: UUID) -> dict[str, Any]:
        """Get a build's status, running step, recent errors, and downloadable images."""
        path = f"v1/builds/{build_id}"
        build = await _request_json(client, path)
        active_step = None
        images = []
        errors = []
        if build["status"] == "running":
            active_step = next(
                (job["step_kind"] for job in build["jobs"] if job["status"] == "running"), None
            )
        elif build["status"] == "success":
            artifacts = await _request_json(client, f"{path}/artifacts")
            images = [
                {
                    "name": artifact["name"],
                    "size_bytes": artifact["size_bytes"],
                    "download_url": str(
                        client.base_url.join(f"v1/artifacts/{UUID(artifact['id'])}/download")
                    ),
                }
                for artifact in artifacts
                if artifact["kind"] == "image"
            ]
        elif build["status"] == "failed":
            events = await _request_json(client, f"{path}/events")
            errors = [
                event["payload"]["error"]
                for event in events
                if event["event_type"] in ("build.failed", "step.failed")
                and event["payload"].get("error")
            ][-5:]
        return {
            "build": build,
            "build_url": str(client.base_url.join(f"builds/{build_id}")),
            "active_step": active_step,
            "images": images,
            "errors": errors,
        }

    @server.tool(annotations=_READ_ONLY)
    async def get_build_logs(
        build_id: UUID, lines: Annotated[int, Field(ge=1, le=200)] = 50
    ) -> dict[str, Any]:
        """Read the last log lines of a build in chronological order."""
        path = f"v1/builds/{build_id}"
        build = await _request_json(client, path)
        total = build["log_line_count"]
        offset = max(0, total - lines)
        logs = await _request_json(
            client, f"{path}/logs", params={"offset": offset, "limit": lines}
        )
        return {"build_id": str(build_id), "total_lines": total, "offset": offset, "lines": logs}

    @server.tool(annotations=_READ_ONLY)
    async def check_plan(
        distribution: str,
        profile: str,
        board: str,
        package_set: str | None = None,
        kernel: str | None = None,
        toolchain: str | None = None,
    ) -> dict[str, Any]:
        """Preview a plan and report blockers without creating or queuing a build."""
        overrides = {
            name: value
            for name, value in {
                "package_set": package_set,
                "kernel": kernel,
                "toolchain": toolchain,
            }.items()
            if value is not None
        }
        target = {"distribution": distribution, "profile": profile, "board": board}
        try:
            plan = await _request_json(
                client, "v1/plan", plan_request={**target, "overrides": overrides}
            )
        except _APIError as exc:
            if exc.status not in (400, 404):
                raise
            return {**target, "valid": False, "errors": [str(exc)]}
        errors = plan["build_errors"]
        return {
            **target,
            "valid": not errors,
            "arch": plan["arch"],
            "boot_scheme": plan["boot_scheme"],
            "resolution_hash": plan["resolution_hash"],
            "issues": plan.get("build_issues", []),
            "errors": errors,
            "missing_artifacts": plan["missing_artifacts"],
            "required_jobs": plan["required_jobs"],
        }

    return server


def _api_url() -> httpx.URL:
    value = os.environ.get("OSFABRICUM_API_URL", "http://127.0.0.1:8000")
    try:
        url = httpx.URL(value)
    except httpx.InvalidURL as exc:
        raise SystemExit("OSFABRICUM_API_URL must be an absolute HTTP or HTTPS URL") from exc
    if (
        url.scheme not in {"http", "https"}
        or not url.host
        or url.userinfo
        or url.query
        or url.fragment
    ):
        raise SystemExit(
            "OSFABRICUM_API_URL must be an absolute HTTP or HTTPS URL "
            "without credentials, query, or fragment"
        )
    return url


async def _serve() -> None:
    token = os.environ.get("OSFABRICUM_API_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(
        base_url=_api_url(), headers=headers, timeout=15.0, trust_env=False
    ) as client:
        await create_server(client).run_stdio_async()


def main() -> None:
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
