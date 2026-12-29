"""YAML configuration loading and validation."""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)

ALIAS_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
TOOL_NAME_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
HOST_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:%\[\]-]*$")
USER_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
# Printable, non-whitespace ASCII so tokens with symbols such as `$`, `%`, `*` work.
API_KEY_PATTERN = re.compile(r"^[\x21-\x7E]+$")
PLACEHOLDER_PATTERN = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

# Used when a string parameter does not declare its own `pattern`.
# Shell metacharacters and whitespace are rejected by default.
DEFAULT_STRING_PATTERN = r"[A-Za-z0-9_./:@%+=,-]+"

ParamType = Literal["string", "int", "bool", "enum"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]

_TYPE_ALIASES = {
    "string": "string",
    "str": "string",
    "int": "int",
    "integer": "int",
    "bool": "bool",
    "boolean": "bool",
    "enum": "enum",
}


class ConfigError(ValueError):
    """Raised when the configuration file is missing or invalid."""


def _normalize_mapping(value: Any, where: str) -> Any:
    """Accept either a mapping or a list of single-entry mappings (the sketch YAML shape)."""
    if isinstance(value, dict):
        return value
    if isinstance(value, list):
        merged: dict[str, Any] = {}
        for index, item in enumerate(value):
            if not isinstance(item, dict):
                raise ConfigError(f"{where}[{index}] must be a mapping")
            for key, val in item.items():
                if key in merged:
                    raise ConfigError(f"duplicate key {key!r} in {where}")
                merged[key] = val
        return merged
    return value


def _format_validation_error(exc: ValidationError) -> str:
    # Deliberately omit input values: validation errors must not echo api_key or hosts.
    parts: list[str] = []
    for err in exc.errors():
        location = ".".join(str(part) for part in err["loc"]) or "<root>"
        parts.append(f"{location}: {err['msg']}")
    return "; ".join(parts)


class SSHConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user: str | None = None
    port: int = Field(default=22, ge=1, le=65535)
    identity_file: str | None = None
    known_hosts: str | None = None
    connect_timeout_seconds: int = Field(default=10, ge=1, le=300)
    command_timeout_seconds: int = Field(default=30, ge=1, le=3600)
    strict_host_key_checking: Literal["yes", "accept-new"] = "yes"

    @field_validator("user")
    @classmethod
    def _validate_user(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not USER_PATTERN.fullmatch(value) or value.startswith("-"):
            raise ValueError(
                "ssh user must contain only letters, digits, '.', '_' or '-' and must not start with '-'"
            )
        return value


class ServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str
    user: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    identity_file: str | None = None
    known_hosts: str | None = None
    password: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _from_string(cls, data: Any) -> Any:
        if isinstance(data, str):
            return {"host": data}
        return data

    @field_validator("host")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        value = value.strip()
        if not HOST_PATTERN.fullmatch(value):
            raise ValueError("server host must be an IP address or hostname without whitespace")
        return value

    @field_validator("user")
    @classmethod
    def _validate_user(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not USER_PATTERN.fullmatch(value) or value.startswith("-"):
            raise ValueError(
                "ssh user must contain only letters, digits, '.', '_' or '-' and must not start with '-'"
            )
        return value


class ParameterSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: ParamType
    description: str | None = None
    pattern: str | None = None
    enum: list[str] | None = None
    default: Any = None

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: Any) -> Any:
        if isinstance(data, str):
            data = {"type": data}
        if isinstance(data, dict) and isinstance(data.get("type"), str):
            raw_type = data["type"]
            if raw_type not in _TYPE_ALIASES:
                raise ValueError(f"unsupported parameter type: {raw_type!r}")
            data = {**data, "type": _TYPE_ALIASES[raw_type]}
        return data

    @model_validator(mode="after")
    def _validate_spec(self) -> "ParameterSpec":
        if self.type == "enum":
            if not self.enum:
                raise ValueError("enum parameters require a non-empty 'enum' list")
            if any(not isinstance(value, str) or not value for value in self.enum):
                raise ValueError("enum values must be non-empty strings")
        elif self.enum is not None:
            raise ValueError("'enum' is only allowed when type is 'enum'")

        if self.pattern is not None:
            if self.type != "string":
                raise ValueError("'pattern' is only allowed when type is 'string'")
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise ValueError(f"invalid pattern: {exc}") from exc

        if self.default is not None:
            try:
                self.validate_value(self.default)
            except ValueError as exc:
                raise ValueError(f"invalid default: {exc}") from exc
        return self

    @property
    def is_required(self) -> bool:
        return self.default is None

    def validate_value(self, value: Any) -> str:
        """Validate a raw argument value and return its shell-quoted replacement text."""
        if self.type == "string":
            if not isinstance(value, str):
                raise ValueError("must be a string")
            pattern = self.pattern or DEFAULT_STRING_PATTERN
            if re.fullmatch(pattern, value) is None:
                raise ValueError(f"does not match allowed pattern {pattern!r}")
            return shlex.quote(value)
        if self.type == "int":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError("must be an integer")
            return str(value)
        if self.type == "bool":
            if not isinstance(value, bool):
                raise ValueError("must be a boolean")
            return "true" if value else "false"
        if self.type == "enum":
            if not isinstance(value, str) or value not in (self.enum or []):
                raise ValueError(f"must be one of {self.enum!r}")
            return shlex.quote(value)
        raise ValueError(f"unsupported parameter type: {self.type}")

    def json_schema(self) -> dict[str, Any]:
        if self.type == "string":
            pattern = self.pattern or DEFAULT_STRING_PATTERN
            if not (pattern.startswith("^") and pattern.endswith("$")):
                pattern = f"^(?:{pattern})$"
            schema: dict[str, Any] = {"type": "string", "pattern": pattern}
        elif self.type == "int":
            schema = {"type": "integer"}
        elif self.type == "bool":
            schema = {"type": "boolean"}
        else:
            schema = {"type": "string", "enum": list(self.enum or [])}
        if self.description:
            schema["description"] = self.description
        if self.default is not None:
            schema["default"] = self.default
        return schema


class CommandConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command: str
    servers: list[str] = Field(default_factory=list)
    parameters: dict[str, ParameterSpec] = Field(default_factory=dict)
    description: str | None = None
    timeout_seconds: int | None = Field(default=None, ge=1, le=3600)
    output_schema: dict[str, Any] | None = Field(default=None, alias="outputSchema")

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: Any) -> Any:
        if isinstance(data, str):
            return {"command": data}
        data = _normalize_mapping(data, "command")
        if isinstance(data, dict):
            if isinstance(data.get("servers"), str):
                data = {**data, "servers": [data["servers"]]}
            if isinstance(data.get("parameters"), list):
                data = {**data, "parameters": _normalize_mapping(data["parameters"], "parameters")}
        return data

    @field_validator("command")
    @classmethod
    def _validate_command(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("command must not be empty")
        if "\x00" in value:
            raise ValueError("command must not contain NUL bytes")
        return value

    @model_validator(mode="after")
    def _validate_placeholders(self) -> "CommandConfig":
        used = set(PLACEHOLDER_PATTERN.findall(self.command))
        defined = set(self.parameters)
        unknown = used - defined
        unused = defined - used
        if unknown:
            raise ValueError(f"command references undefined parameters: {sorted(unknown)}")
        if unused:
            raise ValueError(f"parameters are not used in command: {sorted(unused)}")
        return self


class HTTPConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    path: str = "/mcp"

    @field_validator("host")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9.:\[\]-]+", value):
            raise ValueError("http.host must be an IP address or hostname")
        return value

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        if not value.startswith("/") or any(char.isspace() for char in value):
            raise ValueError("http.path must start with '/' and contain no whitespace")
        return value


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_key: str | None = None
    log_level: LogLevel = "INFO"
    ssh: SSHConfig = Field(default_factory=SSHConfig)
    http: HTTPConfig = Field(default_factory=HTTPConfig)
    servers: dict[str, ServerConfig]
    commands: dict[str, CommandConfig]

    _base_dir: Path = PrivateAttr(default_factory=Path.cwd)

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.upper()
        return value

    @property
    def base_dir(self) -> Path:
        """Directory of the loaded config file; relative paths resolve against it."""
        return self._base_dir

    @model_validator(mode="before")
    @classmethod
    def _normalize(cls, data: Any) -> Any:
        data = _normalize_mapping(data, "config")
        if isinstance(data, dict):
            if isinstance(data.get("servers"), list):
                data = {**data, "servers": _normalize_mapping(data["servers"], "servers")}
            if isinstance(data.get("commands"), list):
                data = {**data, "commands": _normalize_mapping(data["commands"], "commands")}
        return data

    @model_validator(mode="after")
    def _validate_relationships(self) -> "AppConfig":
        if not self.servers:
            raise ValueError("at least one server must be configured")
        if not self.commands:
            raise ValueError("at least one command must be configured")

        seen_hosts: dict[str, str] = {}
        for alias, server in self.servers.items():
            if not ALIAS_PATTERN.fullmatch(alias):
                raise ValueError(
                    f"invalid server alias {alias!r}: use letters, digits, '_' or '-' and start with a letter"
                )
            if server.host == alias:
                raise ValueError(f"server alias {alias!r} must differ from its host")
            if server.host in seen_hosts:
                raise ValueError(
                    f"servers {seen_hosts[server.host]!r} and {alias!r} share the same host"
                )
            seen_hosts[server.host] = alias

        for name, command in self.commands.items():
            if not TOOL_NAME_PATTERN.fullmatch(name):
                raise ValueError(
                    f"invalid command name {name!r}: allowed characters are A-Z, a-z, 0-9, '.', '_' and '-'"
                )
            for alias in command.servers:
                if alias not in self.servers:
                    raise ValueError(f"command {name!r} references unknown server alias {alias!r}")

        if self.api_key is not None and (
            not self.api_key or API_KEY_PATTERN.fullmatch(self.api_key) is None
        ):
            raise ValueError(
                "api_key must be a non-empty token made of printable ASCII without whitespace"
            )
        return self


def load_config(path: str | Path) -> AppConfig:
    config_path = Path(path)
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read config file: {exc}") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML: {exc}") from exc
    if data is None:
        raise ConfigError("config file is empty")
    try:
        config = AppConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError("invalid configuration: " + _format_validation_error(exc)) from exc
    config._base_dir = config_path.resolve().parent
    return config
