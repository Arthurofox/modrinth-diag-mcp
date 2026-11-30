"""Path-confinement, ID validation, and SSRF protection helpers."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlparse

from mcp.server.mcpserver.exceptions import ToolError

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_SPARK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def default_launcher_roots() -> list[Path]:
    """Return standard OS-specific launcher root directories for auto-discovery."""
    home = Path.home()
    candidates: list[Path] = []

    if sys.platform == "win32":
        appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
        candidates.extend(
            [
                appdata / "PrismLauncher" / "instances",
                appdata / "ModrinthApp",
                appdata / "com.modrinth.theseus",
                home / "curseforge" / "minecraft" / "Instances",
                appdata / "ATLauncher" / "instances",
                appdata / ".minecraft",
            ]
        )
    elif sys.platform == "darwin":
        app_support = home / "Library" / "Application Support"
        candidates.extend(
            [
                app_support / "PrismLauncher" / "instances",
                app_support / "ModrinthApp",
                home / "Documents" / "curseforge" / "minecraft" / "Instances",
                app_support / "ATLauncher" / "instances",
                app_support / "minecraft",
            ]
        )
    else:
        xdg_data = Path(os.environ.get("XDG_DATA_HOME", home / ".local" / "share"))
        xdg_config = Path(os.environ.get("XDG_CONFIG_HOME", home / ".config"))
        candidates.extend(
            [
                xdg_data / "PrismLauncher" / "instances",
                home / ".var" / "app" / "org.prismlauncher.PrismLauncher" / "data" / "PrismLauncher" / "instances",
                xdg_data / "ModrinthApp",
                xdg_config / "ModrinthApp",
                home / "curseforge" / "minecraft" / "Instances",
                xdg_data / "ATLauncher" / "instances",
                home / ".var" / "app" / "com.atlauncher.ATLauncher" / "data" / "instances",
                home / ".minecraft",
            ]
        )

    deduped: list[Path] = []
    seen: set[Path] = set()
    for path in candidates:
        resolved = path.resolve(strict=False)
        if resolved not in seen:
            seen.add(resolved)
            deduped.append(resolved)
    return deduped


class AllowedRoots:
    """Whitelist of resolved root directories for local filesystem operations."""

    def __init__(self, roots: Sequence[Path | str]) -> None:
        resolved: list[Path] = []
        seen: set[Path] = set()
        for root in roots:
            p = Path(root).expanduser().resolve(strict=False)
            if p not in seen:
                seen.add(p)
                resolved.append(p)
        if not resolved:
            raise ValueError("AllowedRoots requires at least one root path")
        self.roots: tuple[Path, ...] = tuple(resolved)

    @classmethod
    def from_args_or_env(cls, roots: Sequence[str] | None = None) -> AllowedRoots:
        """Build AllowedRoots from CLI args, MODRINTH_MCP_ALLOWED_ROOTS, or OS defaults."""
        if roots:
            return cls(roots)
        env_val = os.environ.get("MODRINTH_MCP_ALLOWED_ROOTS", "").strip()
        if env_val:
            parts = [p for p in env_val.split(os.pathsep) if p.strip()]
            if parts:
                return cls(parts)
        return cls(default_launcher_roots())

    def contains(self, path: Path) -> bool:
        """Return True when resolved path is within at least one whitelisted root."""
        return any(path.is_relative_to(root) for root in self.roots)


def _reject_null_bytes(raw: str, label: str) -> None:
    if "\x00" in raw:
        raise ToolError(f"Invalid {label}: contains null byte.")


def resolve_safe_path(
    raw_path: str,
    allowed_roots: AllowedRoots,
    *,
    must_exist: bool = False,
) -> Path:
    """Resolve raw_path and ensure it stays strictly inside allowed_roots."""
    if not raw_path or not raw_path.strip():
        raise ToolError("Path cannot be empty.")
    _reject_null_bytes(raw_path, "path")

    expanded = Path(raw_path).expanduser()
    resolved = expanded.resolve(strict=False)

    if not allowed_roots.contains(resolved):
        roots_display = ", ".join(str(r) for r in allowed_roots.roots)
        raise ToolError(
            f"Access denied: '{raw_path}' resolves outside allowed instance roots ({roots_display})."
        )

    if must_exist and not resolved.exists():
        raise ToolError(f"Path does not exist: '{resolved}'.")

    return resolved


def resolve_inside_dir(
    base_dir: Path,
    relative_path: str,
    *,
    must_exist: bool = False,
) -> Path:
    """Resolve relative_path inside base_dir, rejecting absolute paths and traversal."""
    if not relative_path or not relative_path.strip():
        raise ToolError("Relative path cannot be empty.")
    _reject_null_bytes(relative_path, "relative path")

    rel = Path(relative_path)
    if rel.is_absolute() or rel.drive:
        raise ToolError(f"Path must be relative to '{base_dir}': '{relative_path}'.")

    base_resolved = base_dir.resolve(strict=False)
    candidate = (base_resolved / rel).resolve(strict=False)

    if not candidate.is_relative_to(base_resolved):
        raise ToolError(f"Path traversal rejected: '{relative_path}' escapes '{base_resolved}'.")

    if must_exist and not candidate.exists():
        raise ToolError(f"Target file does not exist: '{candidate}'.")

    return candidate


def validate_safe_id(value: str, label: str = "identifier") -> str:
    """Validate an identifier contains only [A-Za-z0-9_-] to prevent path traversal."""
    _reject_null_bytes(value, label)
    if not _SAFE_ID_RE.match(value):
        raise ToolError(
            f"Invalid {label} '{value}': must match ^[A-Za-z0-9_-]{{1,80}}$."
        )
    return value


def validate_spark_url(url: str) -> str:
    """Validate a spark.lucko.me HTTPS URL and return its profile ID."""
    parsed = urlparse(url.strip())
    if parsed.scheme != "https" or parsed.hostname != "spark.lucko.me":
        raise ToolError(
            "Invalid Spark URL: only https://spark.lucko.me/<id> URLs are permitted."
        )
    path_parts = [part for part in parsed.path.split("/") if part]
    if len(path_parts) != 1 or not _SPARK_ID_RE.match(path_parts[0]):
        raise ToolError(
            f"Invalid Spark URL '{url}': expected https://spark.lucko.me/<profile_id>."
        )
    return path_parts[0]


def validate_modrinth_cdn_url(url: str) -> str:
    """Validate that a mod download URL points exclusively to cdn.modrinth.com over HTTPS."""
    parsed = urlparse(url.strip())
    if parsed.scheme != "https" or parsed.hostname != "cdn.modrinth.com":
        raise ToolError(
            f"Refusing download from untrusted host '{parsed.hostname}': only https://cdn.modrinth.com is allowed."
        )
    return url


def resolve_game_dir(instance_dir: Path) -> Path:
    """Resolve the Minecraft game directory inside an instance (handles Prism minecraft/.minecraft)."""
    for sub in ("minecraft", ".minecraft"):
        candidate = instance_dir / sub
        if candidate.is_dir():
            return candidate
    return instance_dir
