"""Tests for dry_run mutations, SHA-512 verification, snapshot rollback, and O(log n) bisection."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from modrinth_diag_mcp.bisector import bisect_crash
from modrinth_diag_mcp.models import ModAction
from modrinth_diag_mcp.modrinth import ModrinthClient
from modrinth_diag_mcp.mutations import (
    check_instance_compatibility,
    edit_mod_config,
    migrate_instance_version,
    modify_instance_mods,
)
from modrinth_diag_mcp.security import AllowedRoots
from modrinth_diag_mcp.snapshots import create_snapshot, list_snapshots, restore_snapshot
from tests.conftest import MockModrinthState, make_fabric_jar


def _make_instance(root: Path, name: str = "Pack") -> Path:
    inst = root / name
    (inst / "mods").mkdir(parents=True)
    (inst / "config").mkdir(parents=True)
    (inst / "profile.json").write_text(
        json.dumps(
            {
                "name": name,
                "game_version": "1.21.1",
                "loader": "fabric",
                "loader_version": "0.16.5",
            }
        ),
        encoding="utf-8",
    )
    return inst


async def test_modify_instance_mods_dry_run_apply_and_rollback(
    sandbox_roots: tuple[Path, AllowedRoots],
    mock_modrinth_state: MockModrinthState,
    mock_modrinth_client: ModrinthClient,
) -> None:
    root, roots = sandbox_roots
    inst = _make_instance(root, "MutPack")
    mods_dir = inst / "mods"
    cfg_file = inst / "config" / "options.toml"
    cfg_file.write_text("vsync = true\n", encoding="utf-8")

    make_fabric_jar(mods_dir / "mod_a.jar", "mod_a", "Mod A")
    (mods_dir / "mod_b.jar.disabled").write_bytes(b"mod-b")

    # Prepare new Modrinth mod for install.
    new_jar_bytes = b"new-mod-jar-bytes"
    mock_modrinth_state.add_project("P_NEW", "newmod", "New Mod")
    mock_modrinth_state.add_version(
        version_id="V_NEW",
        project_id="P_NEW",
        version_number="1.2.3",
        game_versions=["1.21.1"],
        loaders=["fabric"],
        filename="newmod-1.2.3.jar",
        jar_bytes=new_jar_bytes,
    )

    actions = [
        ModAction(op="disable", target="mod_a"),
        ModAction(op="enable", target="mod_b.jar.disabled"),
        ModAction(op="install", target="newmod"),
    ]

    dry = await modify_instance_mods(str(inst), actions, dry_run=True, allowed_roots=roots, client=mock_modrinth_client)
    assert dry.dry_run is True
    assert dry.snapshot_id == "dry-run"
    assert (mods_dir / "mod_a.jar").exists()
    assert not (mods_dir / "newmod-1.2.3.jar").exists()

    applied = await modify_instance_mods(str(inst), actions, dry_run=False, allowed_roots=roots, client=mock_modrinth_client)
    assert applied.dry_run is False
    assert applied.snapshot_id != "dry-run"
    assert (mods_dir / "mod_a.jar.disabled").exists()
    assert (mods_dir / "mod_b.jar").exists()
    assert (mods_dir / "newmod-1.2.3.jar").read_bytes() == new_jar_bytes

    # Also mutate config before rollback to prove config/ is restored too.
    cfg_file.write_text("vsync = false\n", encoding="utf-8")
    rb = restore_snapshot(inst, applied.snapshot_id)
    assert rb.restored is True
    assert rb.files_reverted >= 4
    assert (mods_dir / "mod_a.jar").exists()
    assert (mods_dir / "mod_b.jar.disabled").exists()
    assert not (mods_dir / "newmod-1.2.3.jar").exists()
    assert cfg_file.read_text(encoding="utf-8") == "vsync = true\n"


def test_bisect_crash_full_binary_search_and_abort(
    sandbox_roots: tuple[Path, AllowedRoots],
) -> None:
    root, roots = sandbox_roots
    inst = _make_instance(root, "BisectPack")
    mods_dir = inst / "mods"

    make_fabric_jar(mods_dir / "00_fabric-api.jar", "fabric-api", "Fabric API")
    suspect_names = [f"mod_{i:02d}.jar" for i in range(8)]
    for idx, fname in enumerate(suspect_names):
        make_fabric_jar(mods_dir / fname, f"mod_{idx:02d}", f"Mod {idx}")
    # Pre-existing disabled mod should never be re-enabled by bisect.
    (mods_dir / "pre_disabled.jar.disabled").write_bytes(b"keep-disabled")

    culprit = "mod_05.jar"

    def is_crashing_now() -> bool:
        return (mods_dir / culprit).is_file()

    res = bisect_crash(str(inst), "start", ["fabric-api"], roots)
    assert res.step == 1
    assert res.remaining_suspects == 8
    assert res.culprit_found is None
    assert (mods_dir / "00_fabric-api.jar").is_file()
    assert (mods_dir / "pre_disabled.jar.disabled").is_file()

    steps = 1
    while res.culprit_found is None:
        assert (mods_dir / "00_fabric-api.jar").is_file()
        action = "report_crashed" if is_crashing_now() else "report_worked"
        res = bisect_crash(str(inst), action, [], roots)
        steps += 1
        assert steps <= 5

    assert res.culprit_found == culprit
    # Snapshot should be automatically restored when culprit is isolated.
    for fname in suspect_names:
        assert (mods_dir / fname).is_file()
    assert (mods_dir / "pre_disabled.jar.disabled").is_file()

    # Test abort path restores original state mid-bisect.
    res_start2 = bisect_crash(str(inst), "start", ["fabric-api"], roots)
    assert len(res_start2.current_disabled_batch) == 4
    aborted = bisect_crash(str(inst), "abort", [], roots)
    assert aborted.remaining_suspects == 0
    for fname in suspect_names:
        assert (mods_dir / fname).is_file()

    with pytest.raises(ToolError, match="No active bisect session"):
        bisect_crash(str(inst), "report_crashed", [], roots)


async def test_edit_mod_config_validation_snapshot_and_list_snapshots(
    sandbox_roots: tuple[Path, AllowedRoots],
) -> None:
    root, roots = sandbox_roots
    inst = _make_instance(root, "EditCfgPack")
    cfg = inst / "config" / "sodium.json"
    cfg.write_text('{"vsync": true}\n', encoding="utf-8")

    # Invalid JSON rejected before any write.
    with pytest.raises(ToolError, match="Invalid JSON syntax"):
        edit_mod_config(str(inst), "sodium.json", "{broken", dry_run=False, allowed_roots=roots)

    # Path traversal rejected.
    with pytest.raises(ToolError, match="Path traversal rejected"):
        edit_mod_config(str(inst), "../profile.json", "{}", dry_run=True, allowed_roots=roots)

    # Dry run previews diff without mutating disk.
    dry = edit_mod_config(
        str(inst), "sodium.json", '{"vsync": false}\n', dry_run=True, allowed_roots=roots
    )
    assert dry.dry_run is True
    assert dry.snapshot_id == "dry-run"
    assert '"vsync": false' in dry.preview_diff
    assert cfg.read_text(encoding="utf-8") == '{"vsync": true}\n'

    # Apply creates snapshot, writes file, and list_snapshots finds it.
    applied = edit_mod_config(
        str(inst), "sodium.json", '{"vsync": false}\n', dry_run=False, allowed_roots=roots
    )
    assert applied.dry_run is False
    assert applied.bytes_written > 0
    assert cfg.read_text(encoding="utf-8") == '{"vsync": false}\n'

    snaps = list_snapshots(inst)
    assert len(snaps.snapshots) == 1
    assert snaps.snapshots[0].snapshot_id == applied.snapshot_id
    assert "edit_mod_config:sodium.json" in snaps.snapshots[0].reason

    rb = restore_snapshot(inst, applied.snapshot_id)
    assert rb.restored is True
    assert cfg.read_text(encoding="utf-8") == '{"vsync": true}\n'


async def test_modify_instance_mods_auto_resolves_required_dependencies(
    sandbox_roots: tuple[Path, AllowedRoots],
    mock_modrinth_state: MockModrinthState,
    mock_modrinth_client: ModrinthClient,
) -> None:
    root, roots = sandbox_roots
    inst = _make_instance(root, "DepPack")

    mock_modrinth_state.add_project("P_DEP", "fabric-api", "Fabric API")
    mock_modrinth_state.add_version(
        version_id="V_DEP",
        project_id="P_DEP",
        version_number="0.100.0",
        game_versions=["1.21.1"],
        loaders=["fabric"],
        filename="fabric-api-0.100.0.jar",
        jar_bytes=b"fabric-api-bytes",
    )
    mock_modrinth_state.add_project("P_IRIS", "iris", "Iris")
    mock_modrinth_state.add_version(
        version_id="V_IRIS",
        project_id="P_IRIS",
        version_number="1.8.0",
        game_versions=["1.21.1"],
        loaders=["fabric"],
        filename="iris-1.8.0.jar",
        jar_bytes=b"iris-bytes",
        dependencies=[{"project_id": "P_DEP", "dependency_type": "required"}],
    )

    applied = await modify_instance_mods(
        str(inst),
        [ModAction(op="install", target="iris")],
        dry_run=False,
        allowed_roots=roots,
        client=mock_modrinth_client,
        include_required_deps=True,
    )
    assert len(applied.applied_actions) == 2
    assert (inst / "mods" / "iris-1.8.0.jar").is_file()
    assert (inst / "mods" / "fabric-api-0.100.0.jar").is_file()


async def test_transitive_deps_and_incompatibility_warning(
    sandbox_roots: tuple[Path, AllowedRoots],
    mock_modrinth_state: MockModrinthState,
    mock_modrinth_client: ModrinthClient,
) -> None:
    root, roots = sandbox_roots
    inst = _make_instance(root, "TransitivePack")

    # Existing mod that conflicts with mod_a.
    conflict_jar = inst / "mods" / "optifine.jar"
    make_fabric_jar(conflict_jar, "optifine", "OptiFine")
    mock_modrinth_state.add_project("P_CONFLICT", "optifine", "OptiFine")
    mock_modrinth_state.add_version(
        version_id="V_CONFLICT",
        project_id="P_CONFLICT",
        version_number="1.0.0",
        game_versions=["1.21.1"],
        loaders=["fabric"],
        filename="optifine.jar",
        jar_bytes=conflict_jar.read_bytes(),
    )

    # Transitive chain: mod_a -> mod_b -> mod_c
    mock_modrinth_state.add_project("P_C", "mod-c", "Mod C")
    mock_modrinth_state.add_version(
        version_id="V_C",
        project_id="P_C",
        version_number="1.0.0",
        game_versions=["1.21.1"],
        loaders=["fabric"],
        filename="mod-c.jar",
        jar_bytes=b"mod-c",
    )
    mock_modrinth_state.add_project("P_B", "mod-b", "Mod B")
    mock_modrinth_state.add_version(
        version_id="V_B",
        project_id="P_B",
        version_number="1.0.0",
        game_versions=["1.21.1"],
        loaders=["fabric"],
        filename="mod-b.jar",
        jar_bytes=b"mod-b",
        dependencies=[{"project_id": "P_C", "dependency_type": "required"}],
    )
    mock_modrinth_state.add_project("P_A", "mod-a", "Mod A")
    mock_modrinth_state.add_version(
        version_id="V_A",
        project_id="P_A",
        version_number="1.0.0",
        game_versions=["1.21.1"],
        loaders=["fabric"],
        filename="mod-a.jar",
        jar_bytes=b"mod-a",
        dependencies=[
            {"project_id": "P_B", "dependency_type": "required"},
            {"project_id": "P_CONFLICT", "dependency_type": "incompatible"},
        ],
    )

    res = await modify_instance_mods(
        str(inst),
        [ModAction(op="install", target="mod-a")],
        dry_run=False,
        allowed_roots=roots,
        client=mock_modrinth_client,
        include_required_deps=True,
    )
    assert len(res.applied_actions) == 3
    assert (inst / "mods" / "mod-a.jar").is_file()
    assert (inst / "mods" / "mod-b.jar").is_file()
    assert (inst / "mods" / "mod-c.jar").is_file()
    assert any("Incompatibility detected" in w for w in res.warnings)


async def test_check_instance_compatibility_and_migrate_instance_version(
    sandbox_roots: tuple[Path, AllowedRoots],
    mock_modrinth_state: MockModrinthState,
    mock_modrinth_client: ModrinthClient,
) -> None:
    root, roots = sandbox_roots
    inst = _make_instance(root, "MigratePack")
    mods_dir = inst / "mods"

    # Mod 1: upgradeable from 1.21.1 -> 1.21.4
    j1 = mods_dir / "sodium-0.6.0.jar"
    sha1 = make_fabric_jar(j1, "sodium", "Sodium", "0.6.0")
    mock_modrinth_state.add_project("P_SODIUM", "sodium", "Sodium")
    mock_modrinth_state.add_version(
        version_id="V_SODIUM_OLD",
        project_id="P_SODIUM",
        version_number="0.6.0",
        game_versions=["1.21.1"],
        loaders=["fabric"],
        filename="sodium-0.6.0.jar",
        jar_bytes=j1.read_bytes(),
    )
    mock_modrinth_state.add_version(
        version_id="V_SODIUM_NEW",
        project_id="P_SODIUM",
        version_number="0.7.0",
        game_versions=["1.21.4"],
        loaders=["fabric"],
        filename="sodium-0.7.0.jar",
        jar_bytes=b"sodium-0.7.0-bytes",
        register_hash=False,
    )
    mock_modrinth_state.hash_to_update[sha1] = mock_modrinth_state.versions["V_SODIUM_NEW"]

    # Mod 2: on Modrinth, but blocked (no 1.21.4 build)
    j2 = mods_dir / "oldmod-1.0.jar"
    make_fabric_jar(j2, "oldmod", "Old Mod", "1.0")
    mock_modrinth_state.add_project("P_OLD", "oldmod", "Old Mod")
    mock_modrinth_state.add_version(
        version_id="V_OLD",
        project_id="P_OLD",
        version_number="1.0",
        game_versions=["1.21.1"],
        loaders=["fabric"],
        filename="oldmod-1.0.jar",
        jar_bytes=j2.read_bytes(),
    )

    # Mod 3: local-only JAR not on Modrinth
    make_fabric_jar(mods_dir / "local-only.jar", "localonly", "Local Only", "1.0")

    matrix = await check_instance_compatibility(
        str(inst), "1.21.4", "fabric", roots, mock_modrinth_client
    )
    assert [c.slug for c in matrix.compatible] == ["sodium"]
    assert matrix.missing_updates == ["oldmod"]
    assert matrix.unidentified_local_jars == ["local-only.jar"]

    dry = await migrate_instance_version(
        str(inst),
        target_mc_version="1.21.4",
        target_loader=None,
        dry_run=True,
        disable_incompatible=True,
        allowed_roots=roots,
        client=mock_modrinth_client,
    )
    assert dry.dry_run is True
    assert len(dry.upgraded) == 1
    assert dry.blocked_mods == ["oldmod"]
    assert dry.disabled_mods == ["oldmod-1.0.jar.disabled"]
    assert j1.is_file() and j2.is_file()

    applied = await migrate_instance_version(
        str(inst),
        target_mc_version="1.21.4",
        target_loader=None,
        dry_run=False,
        disable_incompatible=True,
        allowed_roots=roots,
        client=mock_modrinth_client,
    )
    assert applied.dry_run is False
    assert (mods_dir / "sodium-0.7.0.jar").is_file()
    assert not j1.exists()
    assert (mods_dir / "oldmod-1.0.jar.disabled").is_file()
    assert (mods_dir / "local-only.jar").is_file()
    assert json.loads((inst / "profile.json").read_text(encoding="utf-8"))["game_version"] == "1.21.4"

    # Rollback restores all pre-migration JARs.
    rb = restore_snapshot(inst, applied.snapshot_id)
    assert rb.restored is True
    assert j1.is_file() and j2.is_file()
    assert not (mods_dir / "sodium-0.7.0.jar").exists()


def test_snapshot_retention_prunes_oldest(sandbox_roots: tuple[Path, AllowedRoots]) -> None:
    root, _roots = sandbox_roots
    inst = _make_instance(root, "SnapCap")
    for i in range(5):
        create_snapshot(inst, reason=f"step-{i}", max_snapshots=3)
    snaps = list_snapshots(inst)
    assert len(snaps.snapshots) == 3


async def test_modify_instance_mods_auto_rolls_back_on_mid_batch_failure(
    sandbox_roots: tuple[Path, AllowedRoots],
    mock_modrinth_state: MockModrinthState,
    mock_modrinth_client: ModrinthClient,
) -> None:
    root, roots = sandbox_roots
    inst = _make_instance(root, "AtomicPack")
    mods_dir = inst / "mods"
    make_fabric_jar(mods_dir / "mod_a.jar", "mod_a", "Mod A")

    # Second action has a tampered SHA-512 so it fails mid-batch AFTER mod_a was disabled.
    mock_modrinth_state.add_project("P_BAD", "badmod", "Bad Mod")
    mock_modrinth_state.add_version(
        version_id="V_BAD",
        project_id="P_BAD",
        version_number="1.0.0",
        game_versions=["1.21.1"],
        loaders=["fabric"],
        filename="badmod.jar",
        jar_bytes=b"bad-bytes",
        sha512_override="0" * 128,
    )

    with pytest.raises(ToolError, match="automatically rolled back"):
        await modify_instance_mods(
            str(inst),
            [
                ModAction(op="disable", target="mod_a.jar"),
                ModAction(op="install", target="badmod"),
            ],
            dry_run=False,
            allowed_roots=roots,
            client=mock_modrinth_client,
        )

    # mod_a.jar must be restored active and badmod.jar must not exist.
    assert (mods_dir / "mod_a.jar").is_file()
    assert not (mods_dir / "mod_a.jar.disabled").exists()
    assert not (mods_dir / "badmod.jar").exists()
