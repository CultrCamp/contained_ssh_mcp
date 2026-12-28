"""MCP server exposing allowlisted SSH commands as tools."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from mcp.server import MCPServer
from mcp.types import CallToolResult, TextContent, Tool as MCPTool

from .config import PLACEHOLDER_PATTERN, AppConfig, CommandConfig
from .ssh import CommandOutput, SSHExecutor, SSHError, SSHTimeoutError

logger = logging.getLogger(__name__)


class ParameterError(ValueError):
    """Raised when a tool call argument is invalid."""


class CommandRunner(Protocol):
    async def run(self, alias: str, remote_command: str, timeout_seconds: float) -> CommandOutput: ...


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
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


def _error_result(message: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=message)], is_error=True)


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

    async def list_tools(self) -> list[MCPTool]:
        return [
            MCPTool(
                name=spec.name,
                description=spec.description,
                input_schema=spec.input_schema,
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
        return CallToolResult(
            content=[TextContent(type="text", text=format_output(server_alias, output))],
            is_error=False,
        )
