from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import asyncssh
import pytest

from contained_ssh_mcp.config import ServerConfig, SSHConfig
from contained_ssh_mcp.ssh import (
    SSHExecutor,
    SSHError,
    SSHTimeoutError,
    _AcceptNewHostKeyClient,
    build_connect_options,
    build_redactor,
)


def make_public_key() -> asyncssh.SSHKey:
    return asyncssh.generate_private_key("ssh-ed25519").convert_to_public()


def test_build_connect_options_defaults(tmp_path: Path) -> None:
    options = build_connect_options(
        ServerConfig(host="192.0.2.10"),
        SSHConfig(),
        base_dir=tmp_path,
    )

    assert options["host"] == "192.0.2.10"
    assert options["port"] == 22
    assert options["connect_timeout"] == 10
    assert options["encoding"] == "utf-8"
    assert options["errors"] == "replace"
    assert options["known_hosts"] == b""
    assert "username" not in options
    assert "password" not in options
    assert "client_keys" not in options
    assert "client_factory" not in options
    assert set(options) == {"host", "port", "connect_timeout", "encoding", "errors", "known_hosts"}


def test_build_connect_options_resolves_paths_against_config_dir(tmp_path: Path) -> None:
    known_hosts = tmp_path / "state" / "known_hosts"
    known_hosts.parent.mkdir()
    known_hosts.write_text("", encoding="utf-8")
    ssh = SSHConfig(
        user="ops",
        port=2200,
        identity_file="./keys/id_test",
        known_hosts="./state/ignored",
        connect_timeout_seconds=5,
        strict_host_key_checking="yes",
    )
    server = ServerConfig(
        host="192.0.2.11",
        user="root",
        port=2222,
        identity_file="./keys/id_server",
        known_hosts="./state/known_hosts",
        password="secret",
    )

    options = build_connect_options(server, ssh, base_dir=tmp_path)

    assert options["username"] == "root"
    assert options["port"] == 2222
    assert options["password"] == "secret"
    assert options["client_keys"] == [str(tmp_path / "keys" / "id_server")]
    assert options["connect_timeout"] == 5
    assert options["known_hosts"] == str(known_hosts)


def test_build_connect_options_accept_new_uses_client_factory(tmp_path: Path) -> None:
    ssh = SSHConfig(strict_host_key_checking="accept-new")

    options = build_connect_options(ServerConfig(host="192.0.2.10"), ssh, base_dir=tmp_path)

    assert options["known_hosts"] == b""
    client = options["client_factory"]()
    assert isinstance(client, _AcceptNewHostKeyClient)


def test_accept_new_records_unknown_host(tmp_path: Path) -> None:
    known_hosts = tmp_path / "ssh" / "known_hosts"
    client = _AcceptNewHostKeyClient(known_hosts)
    key = make_public_key()

    assert client.validate_host_public_key("192.0.2.10", "192.0.2.10", 22, key) is True

    expected = f"192.0.2.10 {key.export_public_key().decode('ascii')}"
    assert known_hosts.read_text(encoding="utf-8") == expected


def test_accept_new_uses_bracketed_host_for_non_default_port(tmp_path: Path) -> None:
    known_hosts = tmp_path / "known_hosts"
    client = _AcceptNewHostKeyClient(known_hosts)
    key = make_public_key()

    assert client.validate_host_public_key("192.0.2.10", "192.0.2.10", 2222, key) is True

    line = known_hosts.read_text(encoding="utf-8")
    assert line.startswith("[192.0.2.10]:2222 ssh-ed25519 ")


def test_accept_new_rejects_changed_host_key(tmp_path: Path) -> None:
    known_hosts = tmp_path / "known_hosts"
    client = _AcceptNewHostKeyClient(known_hosts)
    original = make_public_key()
    other = make_public_key()

    assert client.validate_host_public_key("192.0.2.10", "192.0.2.10", 22, original) is True
    before = known_hosts.read_text(encoding="utf-8")

    assert client.validate_host_public_key("192.0.2.10", "192.0.2.10", 22, other) is False
    assert known_hosts.read_text(encoding="utf-8") == before


def test_accept_new_accepts_known_host_key(tmp_path: Path) -> None:
    known_hosts = tmp_path / "known_hosts"
    client = _AcceptNewHostKeyClient(known_hosts)
    key = make_public_key()

    assert client.validate_host_public_key("192.0.2.10", "192.0.2.10", 22, key) is True
    assert client.validate_host_public_key("192.0.2.10", "192.0.2.10", 22, key) is True


def test_redactor_replaces_host_with_alias_only() -> None:
    redact = build_redactor({"192.0.2.10": "server1", "192.0.2.11": "server2"})

    text = (
        "ssh: connect to host 192.0.2.10 port 22: Connection refused\n"
        "url=http://192.0.2.11:8080/status\n"
        "other 10.192.0.2.10 and 192.0.2.100 must stay\n"
    )
    result = redact(text)

    assert "connect to host server1 port 22" in result
    assert "url=http://server2:8080/status" in result
    assert "other 10.192.0.2.10 and 192.0.2.100 must stay" in result


def test_redactor_hostname_boundaries() -> None:
    redact = build_redactor({"host1.example.test": "server1"})
    result = redact("host host1.example.test:22 and HOST1.EXAMPLE.TEST and xhost1.example.test and host1.example.test.evil")
    assert result.startswith("host server1:22 and server1")
    assert "xhost1.example.test" in result
    assert "host1.example.test.evil" in result


class FakeConnection:
    def __init__(
        self,
        *,
        result: Any = None,
        run_error: BaseException | None = None,
    ) -> None:
        self.result = result
        self.run_error = run_error
        self.calls: list[tuple[str, bool, float]] = []
        self.closed = False

    async def __aenter__(self) -> FakeConnection:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        self.closed = True
        return False

    async def run(self, command: str, *, check: bool = False, timeout: float) -> Any:
        self.calls.append((command, check, timeout))
        if self.run_error is not None:
            raise self.run_error
        return self.result


def make_executor() -> SSHExecutor:
    return SSHExecutor(
        SSHConfig(),
        {"server1": ServerConfig(host="192.0.2.10")},
    )


async def test_executor_returns_redacted_output(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = FakeConnection(
        result=SimpleNamespace(
            exit_status=3,
            stdout="connected to 192.0.2.10\n",
            stderr="Warning: 192.0.2.10 added\n",
        )
    )
    captured: dict[str, Any] = {}

    async def fake_connect(**kwargs: Any) -> FakeConnection:
        captured.update(kwargs)
        return connection

    monkeypatch.setattr(asyncssh, "connect", fake_connect)

    output = await make_executor().run("server1", "podman ps", 5)

    assert output.exit_code == 3
    assert "server1" in output.stdout
    assert "192.0.2.10" not in output.stdout
    assert "server1" in output.stderr
    assert "192.0.2.10" not in output.stderr
    assert connection.calls == [("podman ps", False, 5)]
    assert connection.closed is True
    assert captured["host"] == "192.0.2.10"


async def test_executor_uses_password_and_port(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = FakeConnection(result=SimpleNamespace(exit_status=0, stdout="", stderr=""))
    captured: dict[str, Any] = {}

    async def fake_connect(**kwargs: Any) -> FakeConnection:
        captured.update(kwargs)
        return connection

    monkeypatch.setattr(asyncssh, "connect", fake_connect)
    executor = SSHExecutor(
        SSHConfig(),
        {"mio": ServerConfig(host="192.0.2.10", user="dietpi", password="secret")},
    )

    await executor.run("mio", "podman ps", 5)

    assert captured["username"] == "dietpi"
    assert captured["password"] == "secret"


async def test_executor_timeout_does_not_leak_host(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = FakeConnection(run_error=TimeoutError())

    async def fake_connect(**kwargs: Any) -> FakeConnection:
        return connection

    monkeypatch.setattr(asyncssh, "connect", fake_connect)

    with pytest.raises(SSHTimeoutError) as exc_info:
        await make_executor().run("server1", "sleep 100", 0.01)

    assert connection.closed is True
    assert "server1" in str(exc_info.value)
    assert "192.0.2.10" not in str(exc_info.value)


async def test_executor_connect_timeout_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_connect(**kwargs: Any) -> FakeConnection:
        raise TimeoutError

    monkeypatch.setattr(asyncssh, "connect", fake_connect)

    with pytest.raises(SSHError) as exc_info:
        await make_executor().run("server1", "podman ps", 5)

    assert "timed out" in str(exc_info.value)
    assert "server1" in str(exc_info.value)
    assert "192.0.2.10" not in str(exc_info.value)


async def test_executor_connect_error_is_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_connect(**kwargs: Any) -> FakeConnection:
        raise asyncssh.HostKeyNotVerifiable("Host key is not trusted for host 192.0.2.10")

    monkeypatch.setattr(asyncssh, "connect", fake_connect)

    with pytest.raises(SSHError) as exc_info:
        await make_executor().run("server1", "podman ps", 5)

    assert "server1" in str(exc_info.value)
    assert "192.0.2.10" not in str(exc_info.value)


async def test_executor_unknown_alias() -> None:
    with pytest.raises(SSHError):
        await make_executor().run("unknown", "podman ps", 5)
