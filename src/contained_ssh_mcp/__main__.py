"""CLI entry point."""

from __future__ import annotations

import argparse
import sys

from .config import ConfigError, load_config
from .http import create_http_app
from .server import SSHCommandServer


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="contained_ssh_mcp",
        description="MCP server that executes allowlisted commands on remote servers over SSH.",
    )
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="Path to the YAML configuration file (default: config.yaml)",
    )
    parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default="stdio",
        help="MCP transport to serve (default: stdio)",
    )
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    if args.transport == "http" and not config.api_key:
        print("config error: api_key is required for the http transport", file=sys.stderr)
        return 2

    server = SSHCommandServer(config)

    if args.transport == "stdio":
        server.run(transport="stdio")
        return 0

    import uvicorn

    app = create_http_app(server, config)
    uvicorn.run(app, host=config.http.host, port=config.http.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
