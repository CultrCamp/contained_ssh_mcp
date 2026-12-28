from __future__ import annotations

import json
from typing import Any

import pytest
from mcp import Client

from contained_ssh_mcp.config import AppConfig
from contained_ssh_mcp.server import (
    ParameterError,
    SSHCommandServer,
    build_tool_specs,
    format_output,
    prepare_command,
)
from contained_ssh_mcp.ssh import CommandOutput, SSHError, SSHTimeoutError


def make_config() -> AppConfig:
    return AppConfig.model_validate(
        {
            "api_key": "test-token",
            "ssh": {"command_timeout_seconds": 30},
            "servers": {
                "server1": "192.0.2.10",
                "server2": {"host": "192.0.2.11", "user": "ops", "port": 2222},
            },
            "commands": {
                "podman_ps": {"command": "podman ps", "servers": ["server1"]},
                "podman_inspect": {
                    "command": "podman inspect {image_name}",
                    "parameters": {"image_name": "string"},
                    "timeout_seconds": 12,
                },
                "logs": {
                    "command": "podman logs --tail {lines} {container}",
                    "parameters": {
                        "lines": {"type": "int", "default": 100},
                        "container": {"type": "string", "pattern": "[a-z0-9-]+"},
                    },
                },
            },
        }
    )


class FakeRunner:
    def __init__(self, output: CommandOutput | None = None, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, str, float]] = []
        self.output = output or CommandOutput(exit_code=0, stdout="ok\n", stderr="")
        self.error = error

    async def run(self, alias: str, remote_command: str, timeout_seconds: float) -> CommandOutput:
        self.calls.append((alias, remote_command, timeout_seconds))
        if self.error is not None:
            raise self.error
        return self.output


def test_tool_schemas_expose_only_aliases() -> None:
    config = make_config()
    specs = build_tool_specs(config)
    serialized = json.dumps({name: spec.input_schema for name, spec in specs.items()})

    assert "192.0.2.10" not in serialized
    assert "192.0.2.11" not in serialized
    assert "192.0.2" not in serialized

    ps_schema = specs["podman_ps"].input_schema
    assert ps_schema["properties"]["server"]["enum"] == ["server1"]
    assert ps_schema["required"] == ["server"]

    inspect_schema = specs["podman_inspect"].input_schema
    assert inspect_schema["properties"]["server"]["enum"] == ["server1", "server2"]
    assert inspect_schema["required"] == ["server", "image_name"]
    assert inspect_schema["additionalProperties"] is False

    logs_schema = specs["logs"].input_schema
    assert logs_schema["required"] == ["server", "container"]
    assert logs_schema["properties"]["lines"]["default"] == 100
    assert logs_schema["properties"]["lines"]["type"] == "integer"


def test_prepare_command_substitutes_and_quotes() -> None:
    config = make_config()
    specs = build_tool_specs(config)

    alias, command = prepare_command(specs["podman_inspect"], {"server": "server2", "image_name": "registry:5000/app:1.0"})
    assert alias == "server2"
    assert command == "podman inspect registry:5000/app:1.0"

    alias, command = prepare_command(specs["logs"], {"server": "server1", "container": "web-1"})
    assert alias == "server1"
    assert command == "podman logs --tail 100 web-1"


def test_prepare_command_rejects_injection_and_bad_arguments() -> None:
    specs = build_tool_specs(make_config())

    with pytest.raises(ParameterError):
        prepare_command(specs["podman_inspect"], {"server": "server1", "image_name": "app; rm -rf /"})
    with pytest.raises(ParameterError):
        prepare_command(specs["podman_inspect"], {"server": "server1"})
    with pytest.raises(ParameterError):
        prepare_command(specs["podman_ps"], {"server": "server2"})
    with pytest.raises(ParameterError):
        prepare_command(specs["podman_ps"], {"server": "server1", "extra": "x"})
    with pytest.raises(ParameterError):
        prepare_command(specs["logs"], {"server": "server1", "container": "web-1", "lines": True})


async def test_server_call_tool_logs_success_and_rejection(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    server = SSHCommandServer(make_config(), FakeRunner())

    with caplog.at_level(logging.INFO, logger="contained_ssh_mcp.server"):
        await server.call_tool("podman_ps", {"server": "server1"})
        await server.call_tool("podman_ps", {"server": "server1", "extra": "x"})

    assert "tool podman_ps on server server1 completed with exit_code=0" in caplog.text
    assert "tool podman_ps rejected: unknown argument(s): extra" in caplog.text


async def test_server_call_tool_success() -> None:
    runner = FakeRunner(CommandOutput(exit_code=0, stdout="container-a\n", stderr=""))
    server = SSHCommandServer(make_config(), runner)

    result = await server.call_tool("podman_ps", {"server": "server1"})

    assert result.is_error is False
    assert runner.calls == [("server1", "podman ps", 30)]
    assert result.content[0].text == "server: server1\nexit_code: 0\nstdout:\ncontainer-a\n"


async def test_server_call_tool_uses_command_timeout() -> None:
    runner = FakeRunner()
    server = SSHCommandServer(make_config(), runner)

    await server.call_tool("podman_inspect", {"server": "server1", "image_name": "app"})

    assert runner.calls == [("server1", "podman inspect app", 12)]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (SSHError("connection failed on server1"), "connection failed on server1"),
        (SSHTimeoutError("command timed out after 5s on server server1"), "command timed out"),
    ],
)
async def test_server_call_tool_errors(error: Exception, expected: str) -> None:
    server = SSHCommandServer(make_config(), FakeRunner(error=error))

    result = await server.call_tool("podman_ps", {"server": "server1"})

    assert result.is_error is True
    assert expected in result.content[0].text


async def test_server_call_tool_unknown_tool_and_bad_args() -> None:
    server = SSHCommandServer(make_config(), FakeRunner())

    unknown = await server.call_tool("missing", {})
    bad_args = await server.call_tool("podman_inspect", {"server": "server1", "image_name": "x;y"})

    assert unknown.is_error is True
    assert bad_args.is_error is True


def test_format_output_includes_alias_and_exit_code() -> None:
    text = format_output("server1", CommandOutput(exit_code=2, stdout="out", stderr="err"))
    assert text == "server: server1\nexit_code: 2\nstdout:\nout\nstderr:\nerr"


async def test_in_process_mcp_client_round_trip() -> None:
    runner = FakeRunner(CommandOutput(exit_code=0, stdout="ok\n", stderr=""))
    server = SSHCommandServer(make_config(), runner)

    async with Client(server) as client:
        tools = await client.list_tools()
        result = await client.call_tool("podman_ps", {"server": "server1"})

    tool_names = [tool.name for tool in tools.tools]
    assert tool_names == ["podman_ps", "podman_inspect", "logs"]
    tool_json = json.dumps([tool.model_dump(by_alias=True) for tool in tools.tools])
    assert "192.0.2.10" not in tool_json
    assert "192.0.2.11" not in tool_json
    assert result.is_error is False
    assert "ok" in result.content[0].text
    assert runner.calls == [("server1", "podman ps", 30)]
