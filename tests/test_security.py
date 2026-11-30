"""Security boundary tests: path traversal, symlink escape, SSRF, and ID checks."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from modrinth_diag_mcp.security import (
    AllowedRoots,
    resolve_inside_dir,
    resolve_safe_path,
    validate_modrinth_cdn_url,
    validate_safe_id,
    validate_spark_url,
)


def test_resolve_safe_path_blocks_traversal_and_outside_roots(tmp_path: Path) -> None:
    allowed_dir = tmp_path / "allowed"
    outside_dir = tmp_path / "outside"
    allowed_dir.mkdir()
    outside_dir.mkdir()
    roots = AllowedRoots([allowed_dir])

    ok = resolve_safe_path(str(allowed_dir / "pack1"), roots)
    assert ok == (allowed_dir / "pack1").resolve()

    with pytest.raises(ToolError, match="outside allowed"):
        resolve_safe_path(str(allowed_dir / ".." / "outside"), roots)

    with pytest.raises(ToolError, match="outside allowed"):
        resolve_safe_path(str(outside_dir), roots)

    with pytest.raises(ToolError, match="null byte"):
        resolve_safe_path("pack\x00evil", roots)


def test_resolve_inside_dir_blocks_traversal_and_absolute_paths(tmp_path: Path) -> None:
    cfg = tmp_path / "config"
    cfg.mkdir()
    (cfg / "sodium.json").write_text("{}", encoding="utf-8")

    ok = resolve_inside_dir(cfg, "sodium.json", must_exist=True)
    assert ok == (cfg / "sodium.json").resolve()

    with pytest.raises(ToolError, match="Path traversal rejected"):
        resolve_inside_dir(cfg, "../secret.txt")

    with pytest.raises(ToolError, match="must be relative"):
        resolve_inside_dir(cfg, str(cfg / "sodium.json"))


def test_symlink_escape_is_blocked(tmp_path: Path) -> None:
    allowed_dir = tmp_path / "allowed"
    outside_dir = tmp_path / "secret_dir"
    allowed_dir.mkdir()
    outside_dir.mkdir()
    (outside_dir / "secret.txt").write_text("secret", encoding="utf-8")
    roots = AllowedRoots([allowed_dir])

    link = allowed_dir / "escape"
    try:
        link.symlink_to(outside_dir, target_is_directory=True)
    except OSError:
        if os.name == "nt":
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(outside_dir)],
                check=True,
                capture_output=True,
            )
        else:
            pytest.skip("Symlink creation not supported")

    with pytest.raises(ToolError, match="outside allowed"):
        resolve_safe_path(str(link / "secret.txt"), roots)


def test_validate_safe_id_and_urls() -> None:
    assert validate_safe_id("20261130T000000Z-ab12cd34", "snapshot_id")
    with pytest.raises(ToolError):
        validate_safe_id("../etc/passwd", "snapshot_id")

    assert validate_spark_url("https://spark.lucko.me/AbCd1234") == "AbCd1234"
    for bad_spark in (
        "http://spark.lucko.me/abc",
        "https://169.254.169.254/latest/meta-data",
        "https://evil.example/abc",
        "https://spark.lucko.me/a/b",
    ):
        with pytest.raises(ToolError):
            validate_spark_url(bad_spark)

    assert validate_modrinth_cdn_url("https://cdn.modrinth.com/data/a/b.jar").startswith("https://")
    with pytest.raises(ToolError):
        validate_modrinth_cdn_url("https://evil.example/mod.jar")
