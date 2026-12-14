"""OSFabricum MCP tool registration and API calls."""

import asyncio
import json
from typing import Any

import httpx
import pytest

_BUILD_ID = "3edd8a56-da0e-485a-80a1-3b5c509a0c69"
_IMAGE_ID = "2861b830-4ac3-4256-9460-3d975ebfbec9"


def test_read_only_tools_use_the_osfabricum_api() -> None:
    pytest.importorskip("mcp")
    from apps.mcp_server import create_server

    requests: list[tuple[str, str]] = []
    build_path = f"/osf/v1/builds/{_BUILD_ID}"
    target = {"distribution": "tinydesk", "profile": "rpi-zero-2w", "board": "rpi-zero-2w"}

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        requests.append((request.method, path))
        if path == "/osf/v1/builds":
            assert dict(request.url.params) == {
                "distribution": "tinydesk",
                "id_prefix": "3edd",
                "status": "success",
                "limit": "2",
            }
            return httpx.Response(200, json=[{"id": _BUILD_ID, **target, "status": "success"}])
        if path == build_path:
            return httpx.Response(
                200, json={"id": _BUILD_ID, "status": "success", "jobs": [], "log_line_count": 120}
            )
        if path == f"{build_path}/artifacts":
            return httpx.Response(
                200,
                json=[
                    {"kind": "rootfs"},
                    {"id": _IMAGE_ID, "kind": "image", "name": "tinydesk", "size_bytes": 2048},
                ],
            )
        if path == f"{build_path}/logs":
            assert dict(request.url.params) == {"offset": "118", "limit": "2"}
            return httpx.Response(200, json=[{"message": "First"}, {"message": "Last"}])
        if path == "/osf/v1/plan":
            plan_request = json.loads(request.content)
            assert plan_request == {**target, "overrides": {"kernel": "linux-rpi"}}
            return httpx.Response(
                200,
                json={
                    "arch": "aarch64",
                    "boot_scheme": "rpi-firmware",
                    "resolution_hash": "sha256:test",
                    "build_issues": [{"field": "packages", "message": "Missing desktop"}],
                    "build_errors": ["Missing desktop"],
                    "missing_artifacts": [],
                    "required_jobs": [],
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {path}")

    async def run() -> None:
        async with httpx.AsyncClient(
            base_url="http://osfabricum.test/osf/", transport=httpx.MockTransport(handle)
        ) as client:
            server = create_server(client)
            tools = await server.list_tools()
            assert {tool.name for tool in tools} == {
                "search_builds",
                "get_build",
                "get_build_logs",
                "check_plan",
            }
            assert all(tool.annotations and tool.annotations.readOnlyHint for tool in tools)

            async def call(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
                _, result = await server.call_tool(tool, arguments)
                assert isinstance(result, dict)
                return result

            search = await call(
                "search_builds",
                {"distribution": "tinydesk", "id_prefix": "3edd", "status": "success", "limit": 2},
            )
            assert (
                search["builds"][0]["build_url"] == f"http://osfabricum.test/osf/builds/{_BUILD_ID}"
            )
            build = await call("get_build", {"build_id": _BUILD_ID})
            assert build["build"]["status"] == "success"
            assert build["images"] == [
                {
                    "name": "tinydesk",
                    "size_bytes": 2048,
                    "download_url": f"http://osfabricum.test/osf/v1/artifacts/{_IMAGE_ID}/download",
                }
            ]
            logs = await call("get_build_logs", {"build_id": _BUILD_ID, "lines": 2})
            assert logs["lines"][-1]["message"] == "Last"
            plan = await call("check_plan", {**target, "kernel": "linux-rpi"})
            assert plan["valid"] is False
            assert plan["issues"][0]["field"] == "packages"

    asyncio.run(run())
    assert [(method, path) for method, path in requests if method != "GET"] == [
        ("POST", "/osf/v1/plan")
    ]
