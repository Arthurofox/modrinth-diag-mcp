"""Tests for .mrpack export and inspection."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from modrinth_diag_mcp.modrinth import ModrinthClient
from modrinth_diag_mcp.mrpack import export_mrpack, inspect_mrpack
from modrinth_diag_mcp.security import AllowedRoots
from tests.conftest import MockModrinthState, make_fabric_jar


async def test_export_and_inspect_mrpack_roundtrip(
    sandbox_roots: tuple[Path, AllowedRoots],
    mock_modrinth_state: MockModrinthState,
    mock_modrinth_client: ModrinthClient,
) -> None:
    root, roots = sandbox_roots
    inst = root / "SharePack"
    (inst / "mods").mkdir(parents=True)
    (inst / "config").mkdir(parents=True)
    (inst / "profile.json").write_text(
        json.dumps(
            {
                "name": "Share Pack",
                "game_version": "1.21.4",
                "loader": "fabric",
                "loader_version": "0.16.10",
            }
        ),
        encoding="utf-8",
    )
    (inst / "config" / "sodium.json").write_text('{"vsync": true}\n', encoding="utf-8")

    # 1 Modrinth client-only mod + 1 local-only override mod
    sodium_jar = inst / "mods" / "sodium.jar"
    make_fabric_jar(sodium_jar, "sodium", "Sodium", "0.6.0")
    mock_modrinth_state.add_project(
        "P_SODIUM", "sodium", "Sodium", client_side="required", server_side="unsupported"
    )
    mock_modrinth_state.add_version(
        version_id="V_SODIUM",
        project_id="P_SODIUM",
        version_number="0.6.0",
        game_versions=["1.21.4"],
        loaders=["fabric"],
        filename="sodium.jar",
        jar_bytes=sodium_jar.read_bytes(),
    )
    make_fabric_jar(inst / "mods" / "custom-local.jar", "custom", "Custom", "1.0.0")

    out_mrpack = root / "exports" / "share-pack.mrpack"
    exported = await export_mrpack(
        str(inst),
        str(out_mrpack),
        roots,
        mock_modrinth_client,
        pack_version="2.0.0",
    )
    assert exported.modrinth_mod_count == 1
    assert exported.override_file_count == 2  # custom-local.jar + sodium.json
    assert exported.total_size_bytes > 0
    assert out_mrpack.is_file()

    inspected = inspect_mrpack(str(out_mrpack), roots)
    assert inspected.name == "Share Pack"
    assert inspected.version_id == "2.0.0"
    assert inspected.mc_version == "1.21.4"
    assert inspected.loader == "fabric"
    assert inspected.loader_version == "0.16.10"
    assert inspected.mod_count == 1
    assert inspected.client_only_count == 1
    assert inspected.overrides_count == 2
    assert inspected.mods[0].filename == "sodium.jar"

    # Reject non-.mrpack output extension and outside-root path.
    with pytest.raises(ToolError, match=r"\.mrpack"):
        await export_mrpack(str(inst), str(root / "bad.zip"), roots, mock_modrinth_client)
    with pytest.raises(ToolError, match="outside allowed"):
        inspect_mrpack(str(root.parent / "outside.mrpack"), roots)
