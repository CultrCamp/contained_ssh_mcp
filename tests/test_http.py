from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
import uvicorn
from mcp import Client
from mcp.client.oauth import BearerAuth
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from contained_ssh_mcp.config import AppConfig
from contained_ssh_mcp.http import BearerAuthMiddleware, create_http_app
from contained_ssh_mcp.server import (
    SERVERS_RESOURCE_URI,
    USAGE_PROMPT_NAME,
    SSHCommandServer,
)
from contained_ssh_mcp.ssh import CommandOutput


class FakeRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, float]] = []

    async def run(self, alias: str, remote_command: str, timeout_seconds: float) -> CommandOutput:
        self.calls.append((alias, remote_command, timeout_seconds))
        return CommandOutput(exit_code=0, stdout="ok\n", stderr="")


def make_config() -> AppConfig:
    return AppConfig.model_validate(
        {
            "api_key": "test-token",
            "http": {"host": "127.0.0.1", "port": 8000, "path": "/mcp"},
            "servers": {"server1": "192.0.2.10"},
            "commands": {"podman_ps": {"command": "podman ps"}},
        }
    )


def test_bearer_auth_middleware() -> None:
    async def endpoint(request: Any) -> JSONResponse:
        return JSONResponse({"ok": True})

    app = Starlette(routes=[Route("/mcp", endpoint, methods=["POST"])])
    app.add_middleware(BearerAuthMiddleware, api_key="test-token")

    with TestClient(app) as client:
        missing = client.post("/mcp")
        wrong_scheme = client.post("/mcp", headers={"Authorization": "Basic test-token"})
        wrong_token = client.post("/mcp", headers={"Authorization": "Bearer nope"})
        valid = client.post("/mcp", headers={"Authorization": "Bearer test-token"})

    assert missing.status_code == 401
    assert missing.headers["www-authenticate"] == "Bearer"
    assert wrong_scheme.status_code == 401
    assert wrong_token.status_code == 401
    assert valid.status_code == 200


def test_create_http_app_requires_api_key() -> None:
    config = make_config()
    config_without_key = config.model_copy(update={"api_key": None})
    server = SSHCommandServer(config_without_key, FakeRunner())

    with pytest.raises(ValueError):
        create_http_app(server, config_without_key)


async def test_streamable_http_end_to_end() -> None:
    config = make_config()
    runner = FakeRunner()
    server = SSHCommandServer(config, runner)
    app = create_http_app(server, config)

    uv_config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    uv_server = uvicorn.Server(uv_config)
    uv_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    task = asyncio.create_task(uv_server.serve())
    while not uv_server.started:
        await asyncio.sleep(0.01)
    port = uv_server.servers[0].sockets[0].getsockname()[1]
    url = f"http://127.0.0.1:{port}/mcp"

    try:
        async with httpx.AsyncClient() as http:
            unauthorized = await http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            unauthorized_prompts = await http.post(url, json={"jsonrpc": "2.0", "id": 2, "method": "prompts/list"})
            unauthorized_resources = await http.post(url, json={"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
        assert unauthorized.status_code == 401
        assert unauthorized_prompts.status_code == 401
        assert unauthorized_resources.status_code == 401

        async with Client(url, auth=BearerAuth("test-token")) as client:
            tools = await client.list_tools()
            prompts = await client.list_prompts()
            prompt_result = await client.get_prompt(USAGE_PROMPT_NAME)
            resources = await client.list_resources()
            resource_result = await client.read_resource(SERVERS_RESOURCE_URI)
            result = await client.call_tool("podman_ps", {"server": "server1"})

        assert [tool.name for tool in tools.tools] == ["podman_ps"]
        assert [prompt.name for prompt in prompts.prompts] == [USAGE_PROMPT_NAME]
        assert "| podman_ps |" in prompt_result.messages[0].content.text
        assert [resource.uri for resource in resources.resources] == [SERVERS_RESOURCE_URI]
        assert json.loads(resource_result.contents[0].text) == {"servers": ["server1"]}
        assert result.is_error is False
        assert "ok" in result.content[0].text
        assert runner.calls == [("server1", "podman ps", 30)]
    finally:
        uv_server.should_exit = True
        await task
