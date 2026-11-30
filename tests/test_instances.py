"""Tests for launcher instance discovery, JAR metadata parsing, inspect_instance_mods, and config reading."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from modrinth_diag_mcp.instances import discover_instances
from modrinth_diag_mcp.mod_inspector import inspect_instance_mods, read_jar_metadata
from modrinth_diag_mcp.modrinth import ModrinthClient
from modrinth_diag_mcp.mutations import list_mod_configs, read_mod_config
from modrinth_diag_mcp.security import AllowedRoots
from tests.conftest import MockModrinthState, make_fabric_jar, make_neoforge_jar


def _build_prism_instance(root: Path, name: str = "MyPrismPack") -> Path:
    inst = root / name
    (inst / "minecraft" / "mods").mkdir(parents=True)
    (inst / "minecraft" / "config").mkdir(parents=True)
    (inst / "instance.cfg").write_text(f"name={name}\n", encoding="utf-8")
    (inst / "mmc-pack.json").write_text(
        json.dumps(
            {
                "formatVersion": 1,
                "components": [
                    {"uid": "net.minecraft", "version": "1.21.1"},
                    {"uid": "net.fabricmc.fabric-loader", "version": "0.16.5"},
                ],
            }
        ),
        encoding="utf-8",
    )
    return inst


def test_discover_instances_prism_modrinth_and_vanilla(tmp_path: Path) -> None:
    prism_root = tmp_path / "prism"
    prism_inst = _build_prism_instance(prism_root, "PrismPack")
    make_fabric_jar(prism_inst / "minecraft" / "mods" / "a.jar", "mod_a", "Mod A")

    # Modrinth App with SQLite app.db + profiles/<folder>
    mr_root = tmp_path / "modrinth"
    mr_inst = mr_root / "profiles" / "NeoPack"
    (mr_inst / "mods").mkdir(parents=True)
    make_neoforge_jar(mr_inst / "mods" / "b.jar", "mod_b", "Mod B")
    conn = sqlite3.connect(mr_root / "app.db")
    try:
        with conn:
            conn.execute(
                "CREATE TABLE profiles (path TEXT, name TEXT, game_version TEXT, mod_loader TEXT, mod_loader_version TEXT)"
            )
            conn.execute(
                "INSERT INTO profiles VALUES (?, ?, ?, ?, ?)",
                ("NeoPack", "Neo Pack", "1.21.1", "neoforge", "21.1.72"),
            )
    finally:
        conn.close()

    # Vanilla .minecraft
    van_root = tmp_path / ".minecraft"
    (van_root / "mods").mkdir(parents=True)
    (van_root / "versions").mkdir()
    (van_root / "launcher_profiles.json").write_text(
        json.dumps({"profiles": {"p1": {"name": "VanillaPlus", "lastVersionId": "1.21.1"}}}),
        encoding="utf-8",
    )

    roots = AllowedRoots([prism_root, mr_root, van_root])
    found = discover_instances(None, roots)
    by_type = {item.launcher_type: item for item in found}

    assert set(by_type) == {"prism", "modrinth", "vanilla"}
    assert by_type["prism"].mc_version == "1.21.1"
    assert by_type["prism"].loader == "fabric"
    assert by_type["prism"].mod_count == 1
    assert by_type["modrinth"].loader == "neoforge"
    assert by_type["modrinth"].loader_version == "21.1.72"
    assert by_type["vanilla"].mc_version == "1.21.1"


def test_discover_modern_modrinth_app_instances_table(tmp_path: Path) -> None:
    mr_root = tmp_path / "ModrinthApp"
    mr_inst = mr_root / "profiles" / "FO Pack"
    (mr_inst / "mods").mkdir(parents=True)
    make_fabric_jar(mr_inst / "mods" / "sodium.jar", "sodium", "Sodium")

    conn = sqlite3.connect(mr_root / "app.db")
    try:
        with conn:
            conn.execute(
                "CREATE TABLE instances (id TEXT, path TEXT, applied_content_set_id TEXT, name TEXT)"
            )
            conn.execute(
                "CREATE TABLE instance_content_sets (id TEXT, game_version TEXT, loader TEXT, loader_version TEXT)"
            )
            conn.execute(
                "INSERT INTO instances VALUES (?, ?, ?, ?)",
                ("local:1", "FO Pack", "cs:1", "Fabulously Optimized"),
            )
            conn.execute(
                "INSERT INTO instance_content_sets VALUES (?, ?, ?, ?)",
                ("cs:1", "1.21.4", "fabric", "0.16.10"),
            )
    finally:
        conn.close()

    found = discover_instances(None, AllowedRoots([mr_root]))
    assert len(found) == 1
    assert found[0].name == "Fabulously Optimized"
    assert found[0].mc_version == "1.21.4"
    assert found[0].loader == "fabric"
    assert found[0].loader_version == "0.16.10"
    assert found[0].mod_count == 1


def test_discover_curseforge_and_atlauncher_instances(tmp_path: Path) -> None:
    cf_root = tmp_path / "curseforge"
    cf_inst = cf_root / "AllTheMods"
    (cf_inst / "mods").mkdir(parents=True)
    make_neoforge_jar(cf_inst / "mods" / "a.jar", "mod_a", "Mod A")
    (cf_inst / "minecraftinstance.json").write_text(
        json.dumps(
            {
                "name": "All The Mods",
                "gameVersion": "1.21.1",
                "baseModLoader": {"name": "neoforge-21.1.72", "forgeVersion": "21.1.72"},
            }
        ),
        encoding="utf-8",
    )

    atl_root = tmp_path / "atlauncher"
    atl_inst = atl_root / "FabPack"
    (atl_inst / "mods").mkdir(parents=True)
    make_fabric_jar(atl_inst / "mods" / "b.jar", "mod_b", "Mod B")
    (atl_inst / "instance.json").write_text(
        json.dumps(
            {
                "id": "1.21.4",
                "launcher": {
                    "name": "AT Fabric Pack",
                    "loaderVersion": {"type": "Fabric", "version": "0.16.10"},
                },
            }
        ),
        encoding="utf-8",
    )

    found = discover_instances(None, AllowedRoots([cf_root, atl_root]))
    by_type = {i.launcher_type: i for i in found}
    assert set(by_type) == {"curseforge", "atlauncher"}
    assert by_type["curseforge"].loader == "neoforge"
    assert by_type["curseforge"].mc_version == "1.21.1"
    assert by_type["atlauncher"].loader == "fabric"
    assert by_type["atlauncher"].mc_version == "1.21.4"

    # Also verify CurseForge Fabric (no forgeVersion, huge versionJson blob) and flat ATLauncher schema.
    cf_fab = cf_root / "FabCF"
    (cf_fab / "mods").mkdir(parents=True)
    (cf_fab / "minecraftinstance.json").write_text(
        json.dumps(
            {
                "name": "FabCF",
                "gameVersion": "1.21.4",
                "baseModLoader": {
                    "name": "fabric-0.16.10-1.21.4",
                    "forgeVersion": None,
                    "versionJson": '{"big":"json-blob-not-a-version"}',
                },
            }
        ),
        encoding="utf-8",
    )
    atl_flat = atl_root / "FlatAT"
    (atl_flat / "mods").mkdir(parents=True)
    (atl_flat / "instance.json").write_text(
        json.dumps(
            {
                "name": "Flat AT Pack",
                "minecraft": "1.20.1",
                "loader": "forge",
                "loaderVersion": "47.2.0",
            }
        ),
        encoding="utf-8",
    )
    found2 = {i.name: i for i in discover_instances(None, AllowedRoots([cf_root, atl_root]))}
    assert found2["FabCF"].loader == "fabric"
    assert found2["FabCF"].loader_version == "0.16.10-1.21.4"
    assert found2["Flat AT Pack"].loader == "forge"
    assert found2["Flat AT Pack"].loader_version == "47.2.0"


def test_read_jar_metadata_handles_fabric_neoforge_and_corrupt(tmp_path: Path) -> None:
    fab = tmp_path / "fab.jar"
    make_fabric_jar(fab, "sodium", "Sodium", "0.6.0", depends={"fabric-api": "*"})
    fab_meta = read_jar_metadata(fab)
    assert fab_meta.mod_id == "sodium"
    assert fab_meta.required_deps == ["fabric-api"]

    neo = tmp_path / "neo.jar"
    make_neoforge_jar(neo, "create", "Create", "6.0.0", required_deps=["flywheel"])
    neo_meta = read_jar_metadata(neo)
    assert neo_meta.mod_id == "create"
    assert neo_meta.required_deps == ["flywheel"]

    corrupt = tmp_path / "corrupt.jar"
    corrupt.write_bytes(b"not-a-zip")
    corrupt_meta = read_jar_metadata(corrupt)
    assert corrupt_meta.mod_id is None


async def test_inspect_instance_mods_identifies_missing_deps_and_updates(
    sandbox_roots: tuple[Path, AllowedRoots],
    mock_modrinth_state: MockModrinthState,
    mock_modrinth_client: ModrinthClient,
) -> None:
    root, roots = sandbox_roots
    inst = _build_prism_instance(root, "TestPack")
    mods_dir = inst / "minecraft" / "mods"

    # Active identified mod (old version) with missing required Modrinth dep and client-only flag.
    old_jar = mods_dir / "sodium-0.5.8.jar"
    old_sha = make_fabric_jar(old_jar, "sodium", "Sodium", "0.5.8")
    mock_modrinth_state.add_project(
        "P_SODIUM", "sodium", "Sodium", client_side="required", server_side="unsupported"
    )
    mock_modrinth_state.add_version(
        version_id="V_SODIUM_OLD",
        project_id="P_SODIUM",
        version_number="0.5.8",
        game_versions=["1.21.1"],
        loaders=["fabric"],
        filename="sodium-0.5.8.jar",
        jar_bytes=old_jar.read_bytes(),
        dependencies=[{"project_id": "P_FABRIC_API", "dependency_type": "required"}],
    )
    mock_modrinth_state.add_version(
        version_id="V_SODIUM_NEW",
        project_id="P_SODIUM",
        version_number="0.6.0",
        game_versions=["1.21.1"],
        loaders=["fabric"],
        filename="sodium-0.6.0.jar",
        jar_bytes=b"new-sodium",
        register_hash=False,
    )
    mock_modrinth_state.hash_to_update[old_sha] = mock_modrinth_state.versions["V_SODIUM_NEW"]

    # Unidentified local jar with missing metadata dep.
    local_jar = mods_dir / "custom.jar"
    make_fabric_jar(local_jar, "custom", "Custom Mod", "1.0.0", depends={"missing-lib": "*"})

    # Disabled mod.
    (mods_dir / "disabled-mod.jar.disabled").write_bytes(b"disabled")

    res = await inspect_instance_mods(str(inst), check_updates=True, allowed_roots=roots, client=mock_modrinth_client)
    assert len(res.identified_mods) == 1
    assert res.identified_mods[0].slug == "sodium"
    assert len(res.unidentified_local_jars) == 1
    assert res.unidentified_local_jars[0].filename == "custom.jar"
    assert res.disabled_mods == ["disabled-mod.jar.disabled"]
    assert {(d.mod_name, d.missing_dep, d.source) for d in res.missing_required_deps} == {
        ("sodium", "P_FABRIC_API", "modrinth"),
        ("custom", "missing-lib", "metadata"),
    }
    assert len(res.available_updates) == 1
    assert res.available_updates[0].latest_version == "0.6.0"
    assert res.client_only_mods == ["sodium-0.5.8.jar"]


async def test_inspect_instance_mods_dedups_local_curseforge_dep_by_slug(
    sandbox_roots: tuple[Path, AllowedRoots],
    mock_modrinth_state: MockModrinthState,
    mock_modrinth_client: ModrinthClient,
) -> None:
    root, roots = sandbox_roots
    inst = _build_prism_instance(root, "MixedDepsPack")
    mods_dir = inst / "minecraft" / "mods"

    # Modrinth mod requiring P_BALM (slug='balm')
    waystones = mods_dir / "waystones.jar"
    make_neoforge_jar(waystones, "waystones", "Waystones", "21.1.0")
    mock_modrinth_state.add_project("P_WAYSTONES", "waystones", "Waystones")
    mock_modrinth_state.add_project("P_BALM", "balm", "Balm")
    mock_modrinth_state.add_version(
        version_id="V_WAY",
        project_id="P_WAYSTONES",
        version_number="21.1.0",
        game_versions=["1.21.1"],
        loaders=["neoforge"],
        filename="waystones.jar",
        jar_bytes=waystones.read_bytes(),
        dependencies=[{"project_id": "P_BALM", "dependency_type": "required"}],
    )

    # Local/CurseForge copy of Balm (not in Modrinth hash map, but embedded modId='balm')
    make_neoforge_jar(mods_dir / "balm-neoforge-cf.jar", "balm", "Balm", "21.0.0")

    res = await inspect_instance_mods(
        str(inst), check_updates=False, allowed_roots=roots, client=mock_modrinth_client
    )
    assert res.missing_required_deps == []


def test_read_mod_config_pagination_and_traversal_block(
    sandbox_roots: tuple[Path, AllowedRoots],
) -> None:
    root, roots = sandbox_roots
    inst = _build_prism_instance(root, "CfgPack")
    cfg_dir = inst / "minecraft" / "config"
    big_lines = [f"key_{i} = {'x' * 200}" for i in range(120)]
    (cfg_dir / "big.toml").write_text("\n".join(big_lines), encoding="utf-8")

    page1 = read_mod_config(str(inst), "big.toml", roots)
    assert page1.truncated is True
    assert page1.format == "toml"
    assert page1.returned_start_line == 1
    assert page1.next_start_line is not None
    assert len(page1.content.encode("utf-8")) <= 15 * 1024

    page2 = read_mod_config(str(inst), "big.toml", roots, start_line=page1.next_start_line)
    assert page2.returned_start_line == page1.next_start_line

    with pytest.raises(ToolError, match="Path traversal rejected"):
        read_mod_config(str(inst), "../mmc-pack.json", roots)

    (cfg_dir / "sub").mkdir()
    (cfg_dir / "sub" / "sodium-options.json").write_text("{}", encoding="utf-8")
    listed_all = list_mod_configs(str(inst), roots)
    assert listed_all.total_count == 2
    assert "sub/sodium-options.json" in listed_all.files
    listed_filtered = list_mod_configs(str(inst), roots, query="sodium")
    assert listed_filtered.files == ["sub/sodium-options.json"]
