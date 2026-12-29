# contained_ssh_mcp

An MCP server that runs only the allowlisted commands defined in YAML on remote servers over SSH and returns the results. Supports STDIO and Streamable HTTP transports.

## Overview

This server restricts MCP clients to running only predefined commands on multiple remote servers. The command allowlist, server aliases, and parameter validation are managed in a single YAML file.

- Only commands registered under `commands` are exposed as MCP tools. No tool accepts an arbitrary command string.
- MCP tool schemas and responses expose only server aliases. Hosts/IPs are stored only in YAML and used internally right before SSH execution.
- When a command defines an `outputSchema` (JSON Schema), it is included in the `tools/list` tool definition, and a successful call also returns the result via `structuredContent`.
- Configured host strings in SSH errors and remote output are replaced with the corresponding alias.
- The MCP Prompt `usage_guide` provides server usage, cautions, and the list of registered tools (Markdown table).
- The MCP Resource `contained-ssh-mcp://servers` provides a read-only JSON list of only the managed server aliases registered in the current configuration.
- The Streamable HTTP endpoint requires the `Authorization: Bearer <api_key>` header.

## Requirements

- Python 3.11 or later
- [uv](https://docs.astral.sh/uv/)

SSH connections are handled by the AsyncSSH library, so a local `ssh` client is not required.

## Quick start

1. Install dependencies.

   ```bash
   uv sync
   ```

2. Copy [config.example.yaml](config.example.yaml) to `config.yaml` and adjust the servers, commands, and `api_key` values. `config.yaml` is included in `.gitignore`.

3. Run with the STDIO transport.

   ```bash
   uv run contained_ssh_mcp --config config.yaml --transport stdio
   ```

4. To run with the Streamable HTTP transport, set `api_key` and pass `--transport http`.

   ```bash
   uv run contained_ssh_mcp --config config.yaml --transport http
   ```

   The default endpoint is `http://127.0.0.1:8000/mcp`.

To execute real remote commands, you need authentication for the target server (`password` or `identity_file`) and a `known_hosts` entry. See [SSH setup](#ssh-setup).

## Container

The `Containerfile` installs dependencies from `uv.lock` and runs the server as a non-root user (`app`). `config.yaml` is not included in the image, so mount it at runtime.

```bash
podman build -t contained_ssh_mcp .

# STDIO
podman run --rm -i \
  -v ./config.yaml:/app/config.yaml:ro \
  contained_ssh_mcp

# Streamable HTTP (set http.host to "0.0.0.0" in config.yaml)
podman run --rm -p 127.0.0.1:8000:8000 \
  -v ./config.yaml:/app/config.yaml:ro \
  contained_ssh_mcp --transport http
```

- The default `known_hosts` path is `known_hosts` relative to the config file directory, i.e. `/app/known_hosts` in the container. It disappears when the container is recreated, so to persist it set `ssh.known_hosts: "/state/known_hosts"` in `config.yaml` and add `-v contained_ssh_mcp:/state`.
- If you mount `config.yaml` at a different path, pass it explicitly such as `--config /config/config.yaml`; the default `known_hosts` path then also becomes that directory (`/config`). On a read-only mount, `accept-new` cannot record host keys, so point `known_hosts` to a writable path.

## Usage

### Tool calls

Each entry in `commands` becomes an MCP tool with the same name. Based on [config.example.yaml](config.example.yaml), the tools and arguments are:

| Tool | Argument example |
| --- | --- |
| `podman_ps` | `{"server": "server1"}` |
| `podman_inspect` | `{"server": "server1", "image_name": "app:latest"}` |
| `podman_logs` | `{"server": "server1", "container": "web-1"}` (`lines` defaults to `100`) |

The `server` value must be one of the aliases allowed for that command. The `server.enum` field in the tool schema lists only the allowed aliases.

A successful remote command returns the alias, exit code, and output as text.

```text
server: server1
exit_code: 0
stdout:
CONTAINER ID  IMAGE  COMMAND  CREATED  STATUS  PORTS  NAMES
```

When a command defines an `outputSchema`, a successful call also returns `structuredContent`. It always contains `server`, `exit_code`, `stdout`, and `stderr`; if the `outputSchema` `properties` include `data`, `stdout` is parsed as JSON and placed in `data`. If `stdout` is not JSON and the schema does not require `data` for that result, `data` is omitted; if it does require it, an error is returned with `is_error: true`.

Even if the remote command ends with a non-zero exit code, execution is treated as completed and `is_error` is left `false` with the value in `exit_code`. The following errors are returned with `is_error: true`.

- Unknown tool name
- Disallowed server alias, unknown argument, missing required argument, type or pattern mismatch
- SSH execution failure, SSH timeout

### Prompts and Resources

MCP Prompts and Resources are supported. `prompts/list`, `prompts/get`, `resources/list`, and `resources/read` are available on both STDIO and Streamable HTTP; on Streamable HTTP they require Bearer authentication like any other request.

| Kind | Name or URI | Content |
| --- | --- | --- |
| Prompt | `usage_guide` | Server usage, cautions, and registered tool names and descriptions as a Markdown table |
| Resource | `contained-ssh-mcp://servers` | List of managed server aliases registered in the current configuration as `{"servers": ["server1", ...]}` JSON |

- The tool table in `usage_guide` is generated at `prompts/get` time from the names and descriptions of the actually registered tools.
- `contained-ssh-mcp://servers` is read-only and contains only aliases. It does not include credentials or connection details such as host, IP, user, port, `password`, `identity_file`, `known_hosts`, or `api_key`.

### Logs

The server writes logs to stderr (stdout is reserved for the MCP protocol on the STDIO transport). The log level is set by the top-level `log_level` in `config.yaml` (default `INFO`; `DEBUG`/`INFO`/`WARNING`/`ERROR`, case-insensitive).

```yaml
log_level: "INFO"
```

- `INFO`: tool call results (server alias, exit code), SSH connection/command completion, parameter validation failures
- `DEBUG`: received tool arguments, substituted remote commands, connection options (user/port/auth method), detailed AsyncSSH logs
- Passwords and `api_key` are never written to logs.

### Streamable HTTP authentication

The HTTP endpoint is `http://<http.host>:<http.port><http.path>`. Every request requires the `Authorization: Bearer <api_key>` header; if the header is missing or the value differs, it returns `401` with `WWW-Authenticate: Bearer`. The STDIO transport does not use `api_key` because it relies on the local process trust boundary.

## Configuration

### Example

The full example is in [config.example.yaml](config.example.yaml).

```yaml
api_key: "change-me-to-a-random-token"   # required for --transport http

http:
  host: "127.0.0.1"
  port: 8000
  path: "/mcp"

ssh:
  port: 22
  connect_timeout_seconds: 10
  command_timeout_seconds: 30
  strict_host_key_checking: "yes"

servers:
  server1: "192.0.2.10"
  server2:
    host: "192.0.2.11"
    user: "root"
    port: 2222

commands:
  podman_ps:
    command: "podman ps"
    servers: ["server1"]
  podman_inspect:
    command: "podman inspect {image_name}"
    parameters:
      image_name:
        type: "string"
        pattern: "[A-Za-z0-9_./:@%+=,-]+"
```

Top-level keys, `servers`, `commands`, command definitions, and `parameters` can also be written as a list of single-key mappings.

### Top level and HTTP

| Key | Default | Required | Description |
| --- | --- | --- | --- |
| `api_key` | — | Yes for HTTP | Bearer token. Printable ASCII excluding whitespace and control characters |
| `log_level` | `INFO` | No | stderr log level. `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `http.host` | `127.0.0.1` | No | Streamable HTTP bind address |
| `http.port` | `8000` | No | Streamable HTTP port |
| `http.path` | `/mcp` | No | Streamable HTTP endpoint path |

### SSH

| Key | Default | Required | Description |
| --- | --- | --- | --- |
| `ssh.user` | Local username | No | Default SSH user applied to all servers |
| `ssh.port` | `22` | No | Default SSH port applied to all servers |
| `ssh.identity_file` | — | No | Default key file path. Relative paths resolve against the config file directory; supports `~` expansion |
| `ssh.known_hosts` | `<config file directory>/known_hosts` | No | known_hosts path. Relative paths resolve against the config file directory; supports `~` expansion |
| `ssh.connect_timeout_seconds` | `10` | No | SSH connection timeout |
| `ssh.command_timeout_seconds` | `30` | No | Command execution timeout. Can be overridden per command with `timeout_seconds` |
| `ssh.strict_host_key_checking` | `yes` | No | `yes` or `accept-new` |

### servers

`servers` maps aliases to hosts. Use the `alias: host` shorthand or an `alias: {host, user, port, identity_file, known_hosts, password}` object.

- An alias must start with a letter and be 1–64 characters of `[A-Za-z0-9_-]`. IP-address forms and values identical to a host are not allowed.
- The same host cannot be assigned to multiple aliases.
- Per-server `user`, `port`, `identity_file`, and `known_hosts` override the `ssh` defaults.
- Specifying `password` uses password authentication. If `identity_file` is also specified, the method accepted by the server is chosen. Passwords are stored in plaintext in `config.yaml`, so do not commit this file.

### commands

| Key | Default | Required | Description |
| --- | --- | --- | --- |
| `commands.<name>.command` | — | Yes | Command template to run remotely. Uses `{parameter}` placeholders |
| `commands.<name>.servers` | `[]` | No | Server aliases allowed to run this command. Empty means all servers |
| `commands.<name>.parameters` | `{}` | No | Parameter definitions. `image_name: "string"` shorthand or a `{type, pattern, enum, default, description}` object |
| `commands.<name>.description` | Generated from command template | No | Tool description |
| `commands.<name>.timeout_seconds` | `ssh.command_timeout_seconds` | No | Per-command timeout |
| `commands.<name>.outputSchema` | — | No | Tool output JSON Schema. When defined, it is exposed as `outputSchema` in `tools/list` and successful `tools/call` responses include `structuredContent` |

`commands.<name>` is the tool name and only `[A-Za-z0-9._-]{1,128}` is allowed. Every defined parameter must be used in the command, and every placeholder in the command must be defined as a parameter.

`outputSchema` is a JSON Schema describing `server`, `exit_code`, `stdout`, `stderr`, and the optional `data` (parsed stdout JSON). See [config.example.yaml](config.example.yaml) for examples.

### parameters

| Type | Validation | Substituted value |
| --- | --- | --- |
| `string` | String matching `pattern` (default `[A-Za-z0-9_./:@%+=,-]+`) in full | POSIX shell-quoted |
| `int` | Integer (booleans rejected) | Integer string |
| `bool` | Boolean | `true` / `false` |
| `enum` | One of the non-empty `enum` list | POSIX shell-quoted |

- A parameter with `default` is optional; without it, it is required. Default values must also pass type and pattern validation.
- `pattern` matches the whole string (`fullmatch`).
- Do not wrap placeholders in the command template in quotes. The server shell-quotes values automatically.

## Architecture

```mermaid
flowchart TD
    Client[MCP client] -->|STDIO| Server[SSHCommandServer]
    Client -->|"Streamable HTTP + Bearer"| Auth[BearerAuthMiddleware] --> Server
    Server -->|"alias, validated remote command"| Executor[SSHExecutor]
    Executor -->|"AsyncSSH (password or key)"| Remote[Remote server]
    Remote -->|"stdout, stderr"| Executor
    Executor -->|"replace configured hosts with aliases"| Server
```

- `SSHCommandServer` builds tool schemas from the configuration and performs argument validation and placeholder substitution. It also registers the configuration-generated `usage_guide` Prompt and the `contained-ssh-mcp://servers` Resource that exposes only managed server aliases.
- `SSHExecutor` connects with AsyncSSH to run commands and replaces configured hosts with aliases in the returned text.
- `BearerAuthMiddleware` checks the Bearer token on every HTTP request to the Streamable HTTP app.

## SSH setup

- Authentication is configured per server via `password` (password) or `identity_file` (public key). Password authentication requires the server to allow `password` or `keyboard-interactive` authentication.
- Passwords and key passphrases are not prompted interactively.
- With the default `strict_host_key_checking: "yes"`, the target server's host key must be registered in `known_hosts` beforehand. On the first connection, verify the fingerprint through a separate channel and register it.
- If automatic registration is needed for the first connection only, use `ssh.strict_host_key_checking: "accept-new"`. After registration, connections are rejected if the host key changes.
- If `known_hosts` is not specified, the `known_hosts` in the directory containing `config.yaml` is used. Relative `identity_file` and `known_hosts` paths also resolve against the config file directory.
- The local `ssh` executable is not used. AsyncSSH's own default behavior (`~/.ssh/config`, SSH agent, default key discovery) remains allowed.

## Development and testing

```bash
uv sync
uv run pytest -q
```

The tests cover configuration validation, parameter validation and shell quoting, host masking, SSH connection option construction and timeouts, STDIO and Streamable HTTP round trips, Prompts and Resources discovery/retrieval, `outputSchema` exposure, and `structuredContent` returns.

## Limitations

- On command timeout the SSH connection is closed, but processes still running on the remote host may continue to run.
- Output masking only replaces host strings configured in YAML with their aliases. If `servers` uses hostnames, actual IPs or other address forms appearing in remote output are not masked.
- The remote shell is assumed to be a POSIX shell (`shlex.quote` is applied).
- The HTTP transport does not provide TLS itself. Bind to loopback (`127.0.0.1`) or use it behind a TLS-terminating reverse proxy.

## License

This project is licensed under the [MIT License](LICENSE).
