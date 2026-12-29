"""MCP server exposing allowlisted SSH commands as tools."""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from mcp.server import MCPServer
from mcp.types import CallToolResult, TextContent, Tool as MCPTool

from .config import PLACEHOLDER_PATTERN, AppConfig, CommandConfig
from .ssh import CommandOutput, SSHExecutor, SSHError, SSHTimeoutError

logger = logging.getLogger(__name__)

USAGE_PROMPT_NAME = "usage_guide"
SERVERS_RESOURCE_URI = "contained-ssh-mcp://servers"
SERVERS_RESOURCE_NAME = "servers"
SERVERS_RESOURCE_MIME_TYPE = "application/json"


class ParameterError(ValueError):
    """Raised when a tool call argument is invalid."""


class StructuredOutputError(ValueError):
    """Raised when command output cannot satisfy the configured outputSchema."""


class CommandRunner(Protocol):
    async def run(self, alias: str, remote_command: str, timeout_seconds: float) -> CommandOutput: ...


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    command: CommandConfig
    allowed_servers: tuple[str, ...]


def build_tool_specs(config: AppConfig) -> dict[str, ToolSpec]:
    all_aliases = tuple(config.servers)
    specs: dict[str, ToolSpec] = {}
    for name, command in config.commands.items():
        allowed = tuple(command.servers) if command.servers else all_aliases
        properties: dict[str, Any] = {
            "server": {
                "type": "string",
                "enum": list(allowed),
                "description": "Alias of the target server.",
            }
        }
        required = ["server"]
        for parameter_name, parameter in command.parameters.items():
            properties[parameter_name] = parameter.json_schema()
            if parameter.is_required:
                required.append(parameter_name)
        schema: dict[str, Any] = {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        }
        description = command.description or f"Run `{command.command}` on an allowed server."
        specs[name] = ToolSpec(
            name=name,
            description=description,
            input_schema=schema,
            output_schema=command.output_schema,
            command=command,
            allowed_servers=allowed,
        )
    return specs


def prepare_command(spec: ToolSpec, arguments: Mapping[str, Any]) -> tuple[str, str]:
    """Validate arguments and return (server alias, remote command)."""
    allowed_keys = {"server", *spec.command.parameters}
    unknown = set(arguments) - allowed_keys
    if unknown:
        raise ParameterError(f"unknown argument(s): {', '.join(sorted(unknown))}")

    server = arguments.get("server")
    if not isinstance(server, str) or server not in spec.allowed_servers:
        raise ParameterError(f"server must be one of: {', '.join(spec.allowed_servers)}")

    values: dict[str, str] = {}
    for parameter_name, parameter in spec.command.parameters.items():
        if parameter_name in arguments:
            raw_value = arguments[parameter_name]
        elif parameter.default is not None:
            raw_value = parameter.default
        else:
            raise ParameterError(f"missing required argument: {parameter_name}")
        try:
            values[parameter_name] = parameter.validate_value(raw_value)
        except ValueError as exc:
            raise ParameterError(f"invalid argument {parameter_name!r}: {exc}") from exc

    remote_command = PLACEHOLDER_PATTERN.sub(lambda match: values[match.group(1)], spec.command.command)
    return server, remote_command


def format_output(alias: str, output: CommandOutput) -> str:
    parts = [f"server: {alias}", f"exit_code: {output.exit_code}"]
    if output.stdout:
        parts.append(f"stdout:\n{output.stdout}")
    if output.stderr:
        parts.append(f"stderr:\n{output.stderr}")
    return "\n".join(parts)


def _schema_requires_data(output_schema: Mapping[str, Any], exit_code: int) -> bool:
    required = output_schema.get("required")
    if isinstance(required, list) and "data" in required:
        return True
    if_schema = output_schema.get("if")
    then_schema = output_schema.get("then")
    if not isinstance(if_schema, Mapping) or not isinstance(then_schema, Mapping):
        return False
    properties = if_schema.get("properties")
    if not isinstance(properties, Mapping):
        return False
    exit_rule = properties.get("exit_code")
    if not isinstance(exit_rule, Mapping) or exit_rule.get("const") != exit_code:
        return False
    then_required = then_schema.get("required")
    return isinstance(then_required, list) and "data" in then_required


def build_structured_content(
    alias: str,
    output: CommandOutput,
    output_schema: Mapping[str, Any],
) -> dict[str, Any]:
    """Build structured tool output matching the configured outputSchema envelope."""
    structured: dict[str, Any] = {
        "server": alias,
        "exit_code": output.exit_code,
        "stdout": output.stdout,
        "stderr": output.stderr,
    }
    properties = output_schema.get("properties")
    if not (isinstance(properties, Mapping) and "data" in properties):
        return structured
    try:
        structured["data"] = json.loads(output.stdout)
    except json.JSONDecodeError as exc:
        if _schema_requires_data(output_schema, output.exit_code):
            raise StructuredOutputError(
                f"stdout is not valid JSON for outputSchema 'data' on server {alias}"
            ) from exc
    return structured


def _error_result(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)


def _escape_markdown_table_cell(value: str) -> str:
    return " ".join(value.splitlines()).replace("|", r"\|")


def build_usage_prompt(tools: list[MCPTool]) -> str:
    """Build the server usage prompt with a Markdown table of registered tools."""
    rows = [
        f"| {_escape_markdown_table_cell(tool.name)} | {_escape_markdown_table_cell(tool.description or '')} |"
        for tool in tools
    ]
    table = "\n".join(["| Tool | Description |", "| --- | --- |", *rows])
    return (
        "# contained_ssh_mcp usage guide\n\n"
        "## Usage\n\n"
        "- Use `tools/list` to inspect the registered tools and their input schemas, then invoke them with `tools/call`.\n"
        "- Each tool takes a `server` argument naming the target server alias. Allowed aliases follow `server.enum` in the tool schema.\n"
        "- Tool arguments are validated against the schema's type, pattern, enum, and default, and are shell-quoted when substituted into the remote command.\n"
        "- A successful call returns text in the `server`, `exit_code`, `stdout`, `stderr` format. "
        "Even when the remote command exits with a non-zero code, `is_error` is `false`, so check `exit_code`.\n"
        "- When a tool defines `outputSchema`, it is exposed in `tools/list`, and a successful call also returns `structuredContent` containing `server`, `exit_code`, `stdout`, `stderr`, and "
        "`data` parsed from stdout JSON (when the schema has a `data` property). "
        "If the schema requires `data` but stdout is not valid JSON, the result is returned with `is_error: true`.\n"
        "- The Streamable HTTP transport requires an `Authorization: Bearer <api_key>` header on every request.\n"
        f"- The list of managed server aliases in the current configuration is available from the resource `{SERVERS_RESOURCE_URI}`.\n\n"
        "## Cautions\n\n"
        "- Only allowlisted commands registered under `commands` can be executed; arbitrary command strings cannot be run.\n"
        "- Tool calls execute commands on real remote servers. Verify the target server alias and arguments before calling.\n"
        "- Tool schemas and responses expose only server aliases; connection details such as host, IP, user, port, password, and key paths are never exposed.\n"
        "- Unknown tools, disallowed server aliases, invalid arguments, SSH connection failures, and timeouts are returned with `is_error: true`.\n"
        "- On command timeout the SSH connection is closed, but processes still running on the remote host may continue to run.\n"
        "- Do not include sensitive information such as passwords or API keys in tool arguments or prompts.\n\n"
        "## Provided tools\n\n"
        f"{table}\n"
    )


class SSHCommandServer(MCPServer):
    """MCPServer subclass with dynamic, config-driven tools."""

    def __init__(self, config: AppConfig, runner: CommandRunner | None = None) -> None:
        super().__init__(
            name="contained_ssh_mcp",
            instructions="Execute allowlisted commands on remote servers identified by alias.",
        )
        self._config = config
        self._tools = build_tool_specs(config)
        self._runner: CommandRunner = runner or SSHExecutor(
            config.ssh, config.servers, base_dir=config.base_dir
        )
        self.prompt(
            name=USAGE_PROMPT_NAME,
            title="contained_ssh_mcp usage guide",
            description="Explains how to use the server, cautions, and the list of provided tools.",
        )(self._usage_prompt)
        self.resource(
            SERVERS_RESOURCE_URI,
            name=SERVERS_RESOURCE_NAME,
            title="Managed servers",
            description=(
                "List of managed server aliases registered in the current configuration. "
                "Does not include credentials or connection details."
            ),
            mime_type=SERVERS_RESOURCE_MIME_TYPE,
        )(self._servers_resource)

    async def _usage_prompt(self) -> str:
        return build_usage_prompt(await self.list_tools())

    def _servers_resource(self) -> str:
        return json.dumps({"servers": list(self._config.servers)}, ensure_ascii=False, indent=2)

    async def list_tools(self) -> list[MCPTool]:
        return [
            MCPTool(
                name=spec.name,
                description=spec.description,
                input_schema=spec.input_schema,
                output_schema=spec.output_schema,
            )
            for spec in self._tools.values()
        ]

    def _tool_input_schema(self, name: str) -> dict[str, Any] | None:
        spec = self._tools.get(name)
        return None if spec is None else spec.input_schema

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        context: Any = None,
    ) -> CallToolResult:
        logger.debug("tool call received: name=%s arguments=%r", name, arguments)
        spec = self._tools.get(name)
        if spec is None:
            logger.warning("unknown tool requested: %s", name)
            return _error_result(f"Unknown tool: {name}")

        try:
            server_alias, remote_command = prepare_command(spec, arguments or {})
        except ParameterError as exc:
            logger.warning("tool %s rejected: %s", name, exc)
            return _error_result(str(exc))

        timeout = spec.command.timeout_seconds or self._config.ssh.command_timeout_seconds
        logger.debug(
            "tool %s on server %s: executing %r (timeout=%ss)",
            name,
            server_alias,
            remote_command,
            timeout,
        )
        try:
            output = await self._runner.run(server_alias, remote_command, timeout)
        except SSHTimeoutError as exc:
            logger.warning("tool %s on server %s failed: %s", name, server_alias, exc)
            return _error_result(str(exc))
        except SSHError as exc:
            logger.warning("tool %s on server %s failed: %s", name, server_alias, exc)
            return _error_result(str(exc))

        logger.info(
            "tool %s on server %s completed with exit_code=%s",
            name,
            server_alias,
            output.exit_code,
        )
        structured_content = None
        if spec.output_schema is not None:
            try:
                structured_content = build_structured_content(
                    server_alias, output, spec.output_schema
                )
            except StructuredOutputError as exc:
                logger.warning(
                    "tool %s on server %s failed outputSchema: %s", name, server_alias, exc
                )
                return _error_result(str(exc))
        return CallToolResult(
            content=[TextContent(type="text", text=format_output(server_alias, output))],
            structured_content=structured_content,
            is_error=False,
        )
