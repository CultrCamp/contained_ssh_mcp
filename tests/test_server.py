from __future__ import annotations

import json
from typing import Any

import pytest
from mcp import Client, MCPError
from mcp.types import Tool as MCPTool

from contained_ssh_mcp.config import AppConfig
from contained_ssh_mcp.server import (
    SERVERS_RESOURCE_MIME_TYPE,
    SERVERS_RESOURCE_NAME,
    SERVERS_RESOURCE_URI,
    USAGE_PROMPT_NAME,
    ParameterError,
    SSHCommandServer,
    build_tool_specs,
    build_usage_prompt,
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
                "server2": {
                    "host": "192.0.2.11",
                    "user": "ops",
                    "port": 2222,
                    "password": "server2-secret",
                },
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


def output_schema_with_data() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "server": {"type": "string"},
            "exit_code": {"type": "integer"},
            "stdout": {"type": "string"},
            "stderr": {"type": "string"},
            "data": {"type": "array", "items": {"type": "object"}},
        },
        "required": ["server", "exit_code", "stdout", "stderr"],
        "additionalProperties": False,
        "if": {
            "properties": {"exit_code": {"const": 0}},
            "required": ["exit_code"],
        },
        "then": {"required": ["data"]},
    }


def make_output_schema_config() -> AppConfig:
    return AppConfig.model_validate(
        {
            "servers": {"server1": "192.0.2.10"},
            "commands": {
                "json_cmd": {
                    "command": "echo '[]'",
                    "description": "Return JSON output.",
                    "outputSchema": output_schema_with_data(),
                },
                "text_cmd": {
                    "command": "echo hi",
                    "description": "Return text output.",
                },
            },
        }
    )


async def test_output_schema_is_exposed_and_structured_content_returned() -> None:
    stdout = '[{"name": "web-1"}]\n'
    runner = FakeRunner(CommandOutput(exit_code=0, stdout=stdout, stderr=""))
    server = SSHCommandServer(make_output_schema_config(), runner)

    async with Client(server) as client:
        listed = await client.list_tools()
        result = await client.call_tool("json_cmd", {"server": "server1"})
        text_result = await client.call_tool("text_cmd", {"server": "server1"})

    tools = {tool.name: tool for tool in listed.tools}
    dumped = tools["json_cmd"].model_dump(by_alias=True)
    assert "inputSchema" in dumped
    assert dumped["outputSchema"] == output_schema_with_data()
    assert tools["text_cmd"].output_schema is None

    assert result.is_error is False
    assert result.structured_content == {
        "server": "server1",
        "exit_code": 0,
        "stdout": stdout,
        "stderr": "",
        "data": [{"name": "web-1"}],
    }
    assert result.content[0].text == f"server: server1\nexit_code: 0\nstdout:\n{stdout}"

    assert text_result.is_error is False
    assert text_result.structured_content is None


async def test_output_schema_omits_data_when_stdout_is_not_json() -> None:
    runner = FakeRunner(CommandOutput(exit_code=1, stdout="error text", stderr="failed"))
    server = SSHCommandServer(make_output_schema_config(), runner)

    async with Client(server) as client:
        await client.list_tools()
        result = await client.call_tool("json_cmd", {"server": "server1"})

    assert result.is_error is False
    assert result.structured_content == {
        "server": "server1",
        "exit_code": 1,
        "stdout": "error text",
        "stderr": "failed",
    }


async def test_output_schema_returns_error_when_required_data_is_not_json() -> None:
    runner = FakeRunner(CommandOutput(exit_code=0, stdout="not json", stderr=""))
    server = SSHCommandServer(make_output_schema_config(), runner)

    async with Client(server) as client:
        await client.list_tools()
        result = await client.call_tool("json_cmd", {"server": "server1"})

    assert result.is_error is True
    assert "stdout is not valid JSON" in result.content[0].text
    assert result.structured_content is None


def test_format_output_includes_alias_and_exit_code() -> None:
    text = format_output("server1", CommandOutput(exit_code=2, stdout="out", stderr="err"))
    assert text == "server: server1\nexit_code: 2\nstdout:\nout\nstderr:\nerr"


def test_build_usage_prompt_escapes_markdown_table_cells() -> None:
    tools = [
        MCPTool(name="first", description="line1\nline2 | pipe", input_schema={"type": "object"}),
        MCPTool(name="second", description=None, input_schema={"type": "object"}),
    ]

    text = build_usage_prompt(tools)

    assert "| Tool | Description |" in text
    assert "| --- | --- |" in text
    assert "| first | line1 line2 \\| pipe |" in text
    assert "| second |  |" in text
    assert "## Usage" in text
    assert "## Cautions" in text


async def test_server_declares_prompts_and_resources_capabilities() -> None:
    server = SSHCommandServer(make_config(), FakeRunner())

    async with Client(server) as client:
        capabilities = client.server_capabilities

    assert capabilities.prompts is not None
    assert capabilities.resources is not None
    assert capabilities.tools is not None


async def test_usage_prompt_contains_registered_tools() -> None:
    server = SSHCommandServer(make_config(), FakeRunner())
    tools = await server.list_tools()

    async with Client(server) as client:
        listed = await client.list_prompts()
        result = await client.get_prompt(USAGE_PROMPT_NAME)

    assert [prompt.name for prompt in listed.prompts] == [USAGE_PROMPT_NAME]
    prompt = listed.prompts[0]
    assert prompt.description
    assert prompt.arguments == []
    assert result.description == prompt.description
    assert len(result.messages) == 1
    message = result.messages[0]
    assert message.role == "user"
    text = message.content.text
    for tool in tools:
        assert f"| {tool.name} | {tool.description} |" in text
    for value in ("192.0.2.10", "192.0.2.11", "server2-secret", "test-token"):
        assert value not in text


async def test_usage_prompt_is_generated_from_current_tools() -> None:
    config = AppConfig.model_validate(
        {
            "servers": {"server1": "192.0.2.10"},
            "commands": {
                "custom_tool": {
                    "command": "echo hi",
                    "description": "Custom tool description.",
                }
            },
        }
    )
    server = SSHCommandServer(config, FakeRunner())

    async with Client(server) as client:
        result = await client.get_prompt(USAGE_PROMPT_NAME)

    text = result.messages[0].content.text
    assert "| custom_tool | Custom tool description. |" in text
    assert "podman_ps" not in text


async def test_servers_resource_exposes_only_aliases() -> None:
    server = SSHCommandServer(make_config(), FakeRunner())

    async with Client(server) as client:
        listed = await client.list_resources()
        result = await client.read_resource(SERVERS_RESOURCE_URI)

    assert [resource.uri for resource in listed.resources] == [SERVERS_RESOURCE_URI]
    resource = listed.resources[0]
    assert resource.name == SERVERS_RESOURCE_NAME
    assert resource.mime_type == SERVERS_RESOURCE_MIME_TYPE
    assert resource.description

    content = result.contents[0]
    assert content.mime_type == SERVERS_RESOURCE_MIME_TYPE
    assert json.loads(content.text) == {"servers": ["server1", "server2"]}

    resource_json = json.dumps(resource.model_dump(by_alias=True))
    for value in ("192.0.2.10", "192.0.2.11", "ops", "2222", "server2-secret", "test-token"):
        assert value not in resource_json
        assert value not in content.text


async def test_unknown_prompt_and_resource_return_protocol_errors() -> None:
    server = SSHCommandServer(make_config(), FakeRunner())

    async with Client(server) as client:
        with pytest.raises(MCPError):
            await client.get_prompt("missing_prompt")
        with pytest.raises(MCPError):
            await client.read_resource("contained-ssh-mcp://missing")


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
