"""SSH command execution and host-to-alias output redaction."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from .config import ServerConfig, SSHConfig

_IPV4_PATTERN = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


class SSHError(RuntimeError):
    """Raised when an SSH command cannot be executed."""


class SSHTimeoutError(SSHError):
    """Raised when an SSH command exceeds its timeout."""


@dataclass(frozen=True)
class CommandOutput:
    exit_code: int
    stdout: str
    stderr: str


def build_redactor(host_to_alias: Mapping[str, str]) -> Callable[[str], str]:
    """Build a function that replaces configured server hosts with their aliases."""
    rules: list[tuple[re.Pattern[str], str]] = []
    for host, alias in sorted(host_to_alias.items(), key=lambda item: len(item[0]), reverse=True):
        escaped = re.escape(host)
        if _IPV4_PATTERN.fullmatch(host):
            pattern = rf"(?<![\d.]){escaped}(?![\d.])"
            flags = 0
        elif ":" in host:
            pattern = rf"(?<![0-9A-Fa-f:]){escaped}(?![0-9A-Fa-f:])"
            flags = 0
        else:
            pattern = rf"(?<![A-Za-z0-9.-]){escaped}(?![A-Za-z0-9.-])"
            flags = re.IGNORECASE
        rules.append((re.compile(pattern, flags), alias))

    def redact(text: str) -> str:
        for regex, alias in rules:
            text = regex.sub(lambda _match, replacement=alias: replacement, text)
        return text

    return redact


def build_ssh_argv(
    server: ServerConfig,
    ssh: SSHConfig,
    remote_command: str,
    *,
    binary: str = "ssh",
) -> list[str]:
    """Build the local `ssh` argument vector for a remote command."""
    argv = [
        binary,
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={ssh.connect_timeout_seconds}",
        "-o",
        f"StrictHostKeyChecking={ssh.strict_host_key_checking}",
    ]

    user = server.user or ssh.user
    if user:
        argv += ["-l", user]

    port = server.port if server.port is not None else ssh.port
    if port != 22:
        argv += ["-p", str(port)]

    identity_file = server.identity_file or ssh.identity_file
    if identity_file:
        argv += ["-i", os.path.expanduser(identity_file), "-o", "IdentitiesOnly=yes"]

    known_hosts = server.known_hosts or ssh.known_hosts
    if known_hosts:
        argv += ["-o", f"UserKnownHostsFile={os.path.expanduser(known_hosts)}"]

    argv += [server.host, remote_command]
    return argv


class SSHExecutor:
    """Runs allowlisted remote commands through the local `ssh` client."""

    def __init__(self, ssh: SSHConfig, servers: Mapping[str, ServerConfig], *, binary: str = "ssh") -> None:
        self._ssh = ssh
        self._servers = dict(servers)
        self._binary = binary
        self._redact = build_redactor({server.host: alias for alias, server in self._servers.items()})

    async def run(self, alias: str, remote_command: str, timeout_seconds: float) -> CommandOutput:
        server = self._servers.get(alias)
        if server is None:
            raise SSHError(f"unknown server alias: {alias}")

        argv = build_ssh_argv(server, self._ssh, remote_command, binary=self._binary)
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise SSHError("ssh executable not found") from exc
        except OSError as exc:
            raise SSHError(f"failed to start ssh: {exc.strerror or exc}") from exc

        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                process.communicate(), timeout=timeout_seconds
            )
        except TimeoutError as exc:
            await _terminate(process)
            raise SSHTimeoutError(
                f"command timed out after {timeout_seconds:g}s on server {alias}"
            ) from exc
        except asyncio.CancelledError:
            await _terminate(process)
            raise

        stdout = self._redact(stdout_bytes.decode("utf-8", errors="replace"))
        stderr = self._redact(stderr_bytes.decode("utf-8", errors="replace"))
        exit_code = process.returncode if process.returncode is not None else -1
        return CommandOutput(exit_code=exit_code, stdout=stdout, stderr=stderr)


async def _terminate(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError, OSError):
            process.kill()
    with contextlib.suppress(Exception):
        await process.wait()
