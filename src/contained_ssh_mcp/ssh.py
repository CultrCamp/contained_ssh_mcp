"""SSH command execution and host-to-alias output redaction."""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncssh

from .config import ServerConfig, SSHConfig

logger = logging.getLogger(__name__)

_IPV4_PATTERN = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_DEFAULT_SSH_PORT = 22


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


def _resolve_path(value: str, base_dir: Path) -> Path:
    path = Path(os.path.expanduser(value))
    if not path.is_absolute():
        path = base_dir / path
    return path


def resolve_known_hosts_path(server: ServerConfig, ssh: SSHConfig, base_dir: Path) -> Path:
    """Return the effective known_hosts path for a server.

    Relative paths and the default resolve against the config directory, so host
    keys are not stored under the user's home directory by default.
    """
    raw = server.known_hosts or ssh.known_hosts
    if raw:
        return _resolve_path(raw, base_dir)
    return base_dir / "known_hosts"


def _known_hosts_token(host: str, port: int) -> str:
    if port != _DEFAULT_SSH_PORT:
        return f"[{host}]:{port}"
    return host


class _AcceptNewHostKeyClient(asyncssh.SSHClient):
    """SSH client that trusts and records a host key only when the host is unknown."""

    def __init__(self, known_hosts_path: Path) -> None:
        self._known_hosts_path = known_hosts_path

    def validate_host_public_key(
        self, host: str, addr: str, port: int, key: asyncssh.SSHKey
    ) -> bool:
        port_arg = None if port == _DEFAULT_SSH_PORT else port
        known = asyncssh.SSHKnownHosts()
        if self._known_hosts_path.is_file():
            known.load(self._known_hosts_path.read_text(encoding="utf-8"))
        host_keys, *other_matches = known.match(host, addr, port_arg)
        if host_keys or any(other_matches):
            # The host already has an entry: never overwrite or accept a different key.
            return key in host_keys
        self._record(host, port, key)
        return True

    def _record(self, host: str, port: int, key: asyncssh.SSHKey) -> None:
        path = self._known_hosts_path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        token = _known_hosts_token(host, port)
        exported = key.export_public_key().decode("ascii")
        prefix = ""
        if path.is_file():
            existing = path.read_text(encoding="utf-8")
            if existing and not existing.endswith("\n"):
                prefix = "\n"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{prefix}{token} {exported}")
        logger.info("recorded new host key for %s in %s", token, path)


def build_connect_options(
    server: ServerConfig,
    ssh: SSHConfig,
    *,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """Build keyword arguments for `asyncssh.connect`."""
    base_dir = base_dir or Path.cwd()
    port = server.port if server.port is not None else ssh.port
    options: dict[str, Any] = {
        "host": server.host,
        "port": port,
        "connect_timeout": ssh.connect_timeout_seconds,
        "encoding": "utf-8",
        "errors": "replace",
    }

    user = server.user or ssh.user
    if user:
        options["username"] = user

    if server.password is not None:
        options["password"] = server.password

    identity_file = server.identity_file or ssh.identity_file
    if identity_file:
        options["client_keys"] = [str(_resolve_path(identity_file, base_dir))]

    known_hosts_path = resolve_known_hosts_path(server, ssh, base_dir)
    # An empty known_hosts value rejects every host key instead of disabling checks.
    options["known_hosts"] = str(known_hosts_path) if known_hosts_path.is_file() else b""
    if ssh.strict_host_key_checking == "accept-new":
        options["client_factory"] = lambda: _AcceptNewHostKeyClient(known_hosts_path)

    return options


class SSHExecutor:
    """Runs allowlisted remote commands over SSH using AsyncSSH."""

    def __init__(
        self,
        ssh: SSHConfig,
        servers: Mapping[str, ServerConfig],
        *,
        base_dir: Path | None = None,
    ) -> None:
        self._ssh = ssh
        self._servers = dict(servers)
        self._base_dir = base_dir or Path.cwd()
        self._redact = build_redactor({server.host: alias for alias, server in self._servers.items()})

    async def run(self, alias: str, remote_command: str, timeout_seconds: float) -> CommandOutput:
        server = self._servers.get(alias)
        if server is None:
            raise SSHError(f"unknown server alias: {alias}")

        options = build_connect_options(server, self._ssh, base_dir=self._base_dir)
        auth = "password" if server.password is not None else (
            "key" if (server.identity_file or self._ssh.identity_file) else "default"
        )
        started = time.monotonic()
        logger.debug(
            "server %s: connecting (user=%s, port=%s, auth=%s)",
            alias,
            server.user or self._ssh.user or "<default>",
            options["port"],
            auth,
        )
        try:
            connection = await asyncssh.connect(**options)
        except TimeoutError as exc:
            message = (
                f"SSH connection timed out after {self._ssh.connect_timeout_seconds:g}s "
                f"on server {alias}"
            )
            logger.warning("server %s: %s", alias, message)
            raise SSHError(message) from exc
        except (asyncssh.Error, OSError, ValueError) as exc:
            message = self._describe_error(alias, exc)
            logger.warning("server %s: %s", alias, message)
            raise SSHError(message) from exc

        logger.debug("server %s: SSH connection established", alias)
        async with connection:
            try:
                logger.debug("server %s: running command: %s", alias, remote_command)
                result = await connection.run(remote_command, check=False, timeout=timeout_seconds)
            except TimeoutError as exc:
                message = f"command timed out after {timeout_seconds:g}s on server {alias}"
                logger.warning("server %s: %s", alias, message)
                raise SSHTimeoutError(message) from exc
            except (asyncssh.Error, OSError) as exc:
                message = self._describe_error(alias, exc)
                logger.warning("server %s: %s", alias, message)
                raise SSHError(message) from exc

        stdout = _as_text(result.stdout)
        stderr = _as_text(result.stderr)
        exit_code = result.exit_status if result.exit_status is not None else -1
        logger.info(
            "server %s: command finished with exit_code=%s in %.2fs",
            alias,
            exit_code,
            time.monotonic() - started,
        )
        return CommandOutput(
            exit_code=exit_code,
            stdout=self._redact(stdout),
            stderr=self._redact(stderr),
        )

    def _describe_error(self, alias: str, exc: BaseException) -> str:
        detail = self._redact(str(exc)).strip() or type(exc).__name__
        return f"SSH error on server {alias}: {detail}"


def _as_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)
