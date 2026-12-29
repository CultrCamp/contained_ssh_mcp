from __future__ import annotations

import json
import sys
import textwrap
from pathlib import Path

from mcp import Client, StdioServerParameters

from contained_ssh_mcp.__main__ import main
from contained_ssh_mcp.server import SERVERS_RESOURCE_URI, USAGE_PROMPT_NAME


def write_config(path: Path) -> None:
    path.write_text(
        textwrap.dedent(
            """
            api_key: "test-token"
            servers:
              server1: "192.0.2.10"
            commands:
              podman_ps:
                command: "podman ps"
                servers: ["server1"]
            """
        ),
        encoding="utf-8",
    )


def test_main_returns_2_on_config_error(tmp_path: Path, capsys) -> None:
    code = main(["--config", str(tmp_path / "missing.yaml"), "--transport", "stdio"])
    assert code == 2
    captured = capsys.readouterr()
    assert "config error" in captured.err


async def test_stdio_transport_end_to_end(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    write_config(config_path)

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "contained_ssh_mcp", "--config", str(config_path), "--transport", "stdio"],
    )

    async with Client(params) as client:
        tools = await client.list_tools()
        prompts = await client.list_prompts()
        prompt_result = await client.get_prompt(USAGE_PROMPT_NAME)
        resources = await client.list_resources()
        resource_result = await client.read_resource(SERVERS_RESOURCE_URI)
        bad_call = await client.call_tool("podman_ps", {"server": "unknown"})

    assert [tool.name for tool in tools.tools] == ["podman_ps"]
    tool_json = json.dumps([tool.model_dump(by_alias=True) for tool in tools.tools])
    assert "192.0.2.10" not in tool_json
    assert [prompt.name for prompt in prompts.prompts] == [USAGE_PROMPT_NAME]
    assert "| podman_ps |" in prompt_result.messages[0].content.text
    assert [resource.uri for resource in resources.resources] == [SERVERS_RESOURCE_URI]
    assert json.loads(resource_result.contents[0].text) == {"servers": ["server1"]}
    assert bad_call.is_error is True
    assert "server must be one of" in bad_call.content[0].text
