"""CLI entrypoint for modrinth-diag-mcp supporting local (stdio) and remote (streamable-http)."""

from __future__ import annotations

import argparse
import os
from collections.abc import Sequence

from modrinth_diag_mcp.modrinth import DEFAULT_USER_AGENT
from modrinth_diag_mcp.security import AllowedRoots
from modrinth_diag_mcp.server import create_server


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="modrinth-diag-mcp",
        description="Modrinth diagnostic and Minecraft instance management MCP server.",
    )
    parser.add_argument(
        "--mode",
        choices=("local", "remote"),
        default="local",
        help="Runtime profile: 'local' (stdio, all 11 tools) or 'remote' (streamable-http, 5 stateless tools).",
    )
    parser.add_argument(
        "--allowed-roots",
        nargs="*",
        default=None,
        help="Whitelisted instance root directories for local mode (overrides MODRINTH_MCP_ALLOWED_ROOTS).",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind host for --mode remote (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Bind port for --mode remote (default: 8000).",
    )
    parser.add_argument(
        "--user-agent",
        default=os.environ.get("MODRINTH_MCP_USER_AGENT", DEFAULT_USER_AGENT),
        help="Custom User-Agent header sent to Modrinth API v2.",
    )
    parser.add_argument(
        "--cache-db",
        default=os.environ.get("MODRINTH_MCP_CACHE_DB"),
        help="Path to SQLite TTL cache file (defaults to OS user cache dir).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    """CLI entrypoint."""
    args = build_parser().parse_args(argv)
    roots = AllowedRoots.from_args_or_env(args.allowed_roots)
    server = create_server(
        mode=args.mode,
        allowed_roots=roots,
        user_agent=args.user_agent,
        cache_path=args.cache_db,
    )
    if args.mode == "local":
        server.run(transport="stdio")
    else:
        server.run(
            transport="streamable-http",
            host=args.host,
            port=args.port,
            streamable_http_path="/mcp",
            stateless_http=True,
        )


if __name__ == "__main__":
    main()
