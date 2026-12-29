from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
from pydantic import ValidationError

from contained_ssh_mcp.config import AppConfig, ConfigError, load_config


def test_load_config_accepts_sketch_yaml_shape(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        textwrap.dedent(
            """
            - api_key: "test-token"
            - servers:
              - server1: "192.0.2.10"
              - server2:
                  host: "192.0.2.11"
                  user: "ops"
                  port: 2222
            - commands:
              - podman_ps:
                - command: "podman ps"
                - servers: ["server1"]
              - podman_inspect:
                - command: "podman inspect {image_name}"
                - parameters:
                  - image_name: "string"
            """
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.api_key == "test-token"
    assert list(config.servers) == ["server1", "server2"]
    assert config.servers["server2"].user == "ops"
    assert config.servers["server2"].port == 2222
    assert config.commands["podman_ps"].servers == ["server1"]
    assert config.commands["podman_inspect"].parameters["image_name"].type == "string"
    assert config.commands["podman_inspect"].parameters["image_name"].is_required is True


def test_load_config_mapping_shape_and_defaults(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        textwrap.dedent(
            """
            api_key: "test-token"
            servers:
              server1: "192.0.2.10"
            commands:
              podman_ps: "podman ps"
            """
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.ssh.port == 22
    assert config.ssh.connect_timeout_seconds == 10
    assert config.ssh.command_timeout_seconds == 30
    assert config.ssh.strict_host_key_checking == "yes"
    assert config.http.host == "127.0.0.1"
    assert config.http.port == 8000
    assert config.http.path == "/mcp"
    assert config.commands["podman_ps"].command == "podman ps"


def test_parameter_types_and_defaults() -> None:
    config = AppConfig.model_validate(
        {
            "servers": {"server1": "192.0.2.10"},
            "commands": {
                "cmd": {
                    "command": "tool {name} {count} {enabled} {mode}",
                    "parameters": {
                        "name": {"type": "string", "pattern": "[a-z]+"},
                        "count": "integer",
                        "enabled": "boolean",
                        "mode": {"type": "enum", "enum": ["fast", "slow"], "default": "fast"},
                    },
                }
            },
        }
    )
    params = config.commands["cmd"].parameters
    assert params["name"].validate_value("abc") == "abc"
    assert params["count"].validate_value(3) == "3"
    assert params["enabled"].validate_value(True) == "true"
    assert params["mode"].validate_value("slow") == "slow"
    assert params["mode"].is_required is False
    assert params["name"].is_required is True


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"servers": {"server1": "192.0.2.10"}, "commands": {"c": {"command": "x", "servers": ["nope"]}}}, "unknown server alias"),
        ({"servers": {"server1": "192.0.2.10"}, "commands": {"c": {"command": "x {missing}"}}}, "undefined parameters"),
        (
            {
                "servers": {"server1": "192.0.2.10"},
                "commands": {"c": {"command": "x", "parameters": {"unused": "string"}}},
            },
            "not used in command",
        ),
        (
            {
                "servers": {"server1": "192.0.2.10", "server2": "192.0.2.10"},
                "commands": {"c": {"command": "x"}},
            },
            "share the same host",
        ),
        (
            {"servers": {"192.0.2.10": "192.0.2.10"}, "commands": {"c": {"command": "x"}}},
            "invalid server alias",
        ),
        (
            {"servers": {"server1": "192.0.2.10"}, "commands": {"c": {"command": "x", "parameters": {"a": {"type": "enum"}}}}},
            "non-empty 'enum'",
        ),
        (
            {"servers": {"server1": "192.0.2.10"}, "commands": {"c": {"command": "x {a}", "parameters": {"a": {"type": "string", "pattern": "["}}}}},
            "invalid pattern",
        ),
        ({"api_key": "bad key", "servers": {"server1": "192.0.2.10"}, "commands": {"c": {"command": "x"}}}, "api_key"),
    ],
)
def test_invalid_configs_are_rejected(data: dict, message: str) -> None:
    with pytest.raises(ValidationError) as exc_info:
        AppConfig.model_validate(data)
    assert message in str(exc_info.value)


def test_load_config_sets_base_dir(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        textwrap.dedent(
            """
            servers:
              server1: "192.0.2.10"
            commands:
              c: "echo hi"
            """
        ),
        encoding="utf-8",
    )

    config = load_config(config_path)

    assert config.base_dir == tmp_path.resolve()


def test_log_level_defaults_and_normalization() -> None:
    base = {
        "servers": {"server1": "192.0.2.10"},
        "commands": {"c": "echo hi"},
    }
    assert AppConfig.model_validate(base).log_level == "INFO"
    assert AppConfig.model_validate({**base, "log_level": "debug"}).log_level == "DEBUG"
    with pytest.raises(ValidationError):
        AppConfig.model_validate({**base, "log_level": "verbose"})


def test_server_password_and_symbol_api_key_are_accepted() -> None:
    config = AppConfig.model_validate(
        {
            "api_key": "test-token$with%symbols*+=/",
            "servers": {
                "mio": {"host": "192.0.2.10", "user": "dietpi", "password": "secret"},
                "kanata": "192.0.2.11",
            },
            "commands": {"podman_ps": "podman ps"},
        }
    )
    assert config.servers["mio"].password == "secret"
    assert config.servers["kanata"].password is None


def test_load_config_error_does_not_echo_secret(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        textwrap.dedent(
            """
            api_key: 987654321
            servers:
              server1: "192.0.2.10"
            commands:
              c: "echo hi"
            """
        ),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as exc_info:
        load_config(config_path)
    assert "987654321" not in str(exc_info.value)


def test_missing_file_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_config(tmp_path / "missing.yaml")


def test_output_schema_is_parsed() -> None:
    schema = {
        "type": "object",
        "properties": {
            "server": {"type": "string"},
            "exit_code": {"type": "integer"},
            "stdout": {"type": "string"},
            "stderr": {"type": "string"},
        },
        "required": ["server", "exit_code", "stdout", "stderr"],
        "additionalProperties": False,
    }
    config = AppConfig.model_validate(
        {
            "servers": {"server1": "192.0.2.10"},
            "commands": {
                "cmd": {
                    "command": "echo hi",
                    "outputSchema": schema,
                }
            },
        }
    )
    command = config.commands["cmd"]
    assert command.output_schema == schema
    assert command.model_dump(by_alias=True)["outputSchema"] == schema


def test_output_schema_must_be_a_mapping() -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate(
            {
                "servers": {"server1": "192.0.2.10"},
                "commands": {
                    "cmd": {
                        "command": "echo hi",
                        "outputSchema": ["not", "an", "object"],
                    }
                },
            }
        )


def test_example_config_is_valid() -> None:
    example = Path(__file__).resolve().parents[1] / "config.example.yaml"
    config = load_config(example)
    assert list(config.servers) == ["server1", "server2"]
    assert list(config.commands) == ["podman_ps", "podman_inspect", "podman_logs"]
    assert config.commands["podman_ps"].output_schema is not None
    assert config.commands["podman_ps"].output_schema["properties"]["data"]["type"] == "array"
    assert config.commands["podman_logs"].output_schema is not None
