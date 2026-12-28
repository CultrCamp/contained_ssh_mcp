from __future__ import annotations

import asyncio
import os

import pytest

from contained_ssh_mcp.config import ServerConfig, SSHConfig
from contained_ssh_mcp.ssh import (
    SSHExecutor,
    SSHError,
    SSHTimeoutError,
    build_redactor,
    build_ssh_argv,
)


def test_build_ssh_argv_defaults() -> None:
    argv = build_ssh_argv(
        ServerConfig(host="192.0.2.10"),
        SSHConfig(),
        "podman ps",
    )
    assert argv == [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "StrictHostKeyChecking=yes",
        "192.0.2.10",
        "podman ps",
    ]


def test_build_ssh_argv_overrides() -> None:
    ssh = SSHConfig(
        user="ops",
        port=2200,
        identity_file="~/.ssh/id_test",
        known_hosts="~/.ssh/known_test",
        connect_timeout_seconds=5,
        strict_host_key_checking="accept-new",
    )
    server = ServerConfig(
        host="192.0.2.11",
        user="root",
        port=2222,
        identity_file="~/.ssh/id_server",
        known_hosts="~/.ssh/known_server",
    )

    argv = build_ssh_argv(server, ssh, "echo hi")

    assert argv == [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-l",
        "root",
        "-p",
        "2222",
        "-i",
        os.path.expanduser("~/.ssh/id_server"),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        f"UserKnownHostsFile={os.path.expanduser('~/.ssh/known_server')}",
        "192.0.2.11",
        "echo hi",
    ]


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


class FakeProcess:
    def __init__(
        self, stdout: bytes = b"", stderr: bytes = b"", returncode: int | None = None, hang: bool = False
    ) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode
        self.hang = hang
        self.killed = False

    async def communicate(self) -> tuple[bytes, bytes]:
        if self.hang and not self.killed:
            await asyncio.sleep(10)
        return self.stdout, self.stderr

    async def wait(self) -> int:
        return self.returncode if self.returncode is not None else -9

    def kill(self) -> None:
        self.killed = True


def make_executor() -> SSHExecutor:
    return SSHExecutor(
        SSHConfig(),
        {"server1": ServerConfig(host="192.0.2.10")},
    )


async def test_executor_returns_redacted_output(monkeypatch: pytest.MonkeyPatch) -> None:
    process = FakeProcess(
        stdout=b"connected to 192.0.2.10\n",
        stderr=b"Warning: 192.0.2.10 added\n",
        returncode=3,
    )
    captured: dict[str, object] = {}

    async def fake_create(*args: object, **kwargs: object) -> FakeProcess:
        captured["argv"] = list(args)
        captured["kwargs"] = kwargs
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)

    output = await make_executor().run("server1", "podman ps", 5)

    assert output.exit_code == 3
    assert "server1" in output.stdout
    assert "192.0.2.10" not in output.stdout
    assert "server1" in output.stderr
    assert "192.0.2.10" not in output.stderr
    assert captured["argv"][-2:] == ["192.0.2.10", "podman ps"]


async def test_executor_timeout_does_not_leak_host(monkeypatch: pytest.MonkeyPatch) -> None:
    process = FakeProcess(hang=True)

    async def fake_create(*args: object, **kwargs: object) -> FakeProcess:
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)

    with pytest.raises(SSHTimeoutError) as exc_info:
        await make_executor().run("server1", "sleep 100", 0.01)

    assert process.killed is True
    assert "server1" in str(exc_info.value)
    assert "192.0.2.10" not in str(exc_info.value)


async def test_executor_missing_ssh_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_create(*args: object, **kwargs: object) -> FakeProcess:
        raise FileNotFoundError

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)

    with pytest.raises(SSHError) as exc_info:
        await make_executor().run("server1", "podman ps", 5)

    assert str(exc_info.value) == "ssh executable not found"


async def test_executor_unknown_alias() -> None:
    with pytest.raises(SSHError):
        await make_executor().run("unknown", "podman ps", 5)
