"""Snapshot backup and instant rollback for instance mods/ and config/ directories."""

from __future__ import annotations

import hashlib
import json
import secrets
import shutil
from datetime import UTC, datetime
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError

from modrinth_diag_mcp.models import RollbackResult, SnapshotInfo, SnapshotListResult
from modrinth_diag_mcp.security import resolve_game_dir, validate_safe_id

_SNAPSHOT_ROOT_NAME = ".modrinth-mcp-snapshots"
_TRACKED_DIRS = ("mods", "config")
DEFAULT_MAX_SNAPSHOTS = 10


def _file_digest(path: Path) -> bytes:
    h = hashlib.blake2b(digest_size=16)
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h.update(chunk)
    return h.digest()


def _collect_tree_hashes(root: Path) -> dict[Path, bytes]:
    if not root.is_dir():
        return {}
    result: dict[Path, bytes] = {}
    for p in root.rglob("*"):
        if p.is_file():
            result[p.relative_to(root)] = _file_digest(p)
    return result


def _copy_tree_safe(src: Path, dst: Path, allowed_base: Path) -> None:
    if not src.is_dir():
        return
    base_resolved = allowed_base.resolve()
    for item in src.rglob("*"):
        if item.is_symlink():
            target = item.resolve(strict=False)
            if not target.is_relative_to(base_resolved):
                raise ToolError(f"Refusing to snapshot symlink escaping instance: '{item}'.")
    shutil.copytree(src, dst, symlinks=False)


def _prune_old_snapshots(snapshots_root: Path, max_snapshots: int) -> None:
    if max_snapshots < 1 or not snapshots_root.is_dir():
        return
    dirs = sorted(
        (p for p in snapshots_root.iterdir() if p.is_dir()),
        key=lambda p: p.name,
        reverse=True,
    )
    for stale in dirs[max_snapshots:]:
        shutil.rmtree(stale, ignore_errors=True)


def create_snapshot(
    instance_dir: Path,
    reason: str,
    *,
    max_snapshots: int = DEFAULT_MAX_SNAPSHOTS,
) -> str:
    """Create a full backup snapshot of <game_dir>/mods and <game_dir>/config."""
    game_dir = resolve_game_dir(instance_dir)
    snapshots_root = instance_dir / _SNAPSHOT_ROOT_NAME
    snapshots_root.mkdir(parents=True, exist_ok=True)

    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    snapshot_id = f"{ts}-{secrets.token_hex(4)}"
    snap_dir = snapshots_root / snapshot_id
    snap_dir.mkdir(parents=True, exist_ok=False)

    manifest: dict[str, object] = {
        "snapshot_id": snapshot_id,
        "created_at": ts,
        "reason": reason,
        "tracked": {},
    }
    tracked_meta: dict[str, bool] = {}
    for folder in _TRACKED_DIRS:
        src = game_dir / folder
        exists = src.is_dir()
        tracked_meta[folder] = exists
        if exists:
            _copy_tree_safe(src, snap_dir / folder, game_dir)
    manifest["tracked"] = tracked_meta
    (snap_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    _prune_old_snapshots(snapshots_root, max_snapshots)
    return snapshot_id


def restore_snapshot(instance_dir: Path, snapshot_id: str) -> RollbackResult:
    """Restore <game_dir>/mods and <game_dir>/config from a prior snapshot_id."""
    safe_id = validate_safe_id(snapshot_id, "snapshot_id")
    snap_dir = (instance_dir / _SNAPSHOT_ROOT_NAME / safe_id).resolve(strict=False)
    snapshots_root = (instance_dir / _SNAPSHOT_ROOT_NAME).resolve(strict=False)
    if not snap_dir.is_relative_to(snapshots_root) or not snap_dir.is_dir():
        raise ToolError(f"Snapshot '{safe_id}' not found in '{instance_dir}'.")

    manifest_path = snap_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ToolError(f"Snapshot '{safe_id}' is missing manifest.json.")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tracked = manifest.get("tracked") or {}
    game_dir = resolve_game_dir(instance_dir)

    files_reverted = 0
    for folder in _TRACKED_DIRS:
        live_dir = game_dir / folder
        backup_dir = snap_dir / folder

        live_hashes = _collect_tree_hashes(live_dir)
        backup_hashes = _collect_tree_hashes(backup_dir) if tracked.get(folder, backup_dir.is_dir()) else {}

        all_rel_paths = set(live_hashes) | set(backup_hashes)
        for rel in all_rel_paths:
            if live_hashes.get(rel) != backup_hashes.get(rel):
                files_reverted += 1

        if live_dir.exists():
            shutil.rmtree(live_dir)
        if tracked.get(folder, backup_dir.is_dir()) and backup_dir.is_dir():
            shutil.copytree(backup_dir, live_dir, symlinks=False)

    return RollbackResult(restored=True, files_reverted=files_reverted)


def list_snapshots(instance_dir: Path) -> SnapshotListResult:
    """List available snapshots for an instance, newest first."""
    snapshots_root = instance_dir / _SNAPSHOT_ROOT_NAME
    if not snapshots_root.is_dir():
        return SnapshotListResult(snapshots=[])

    items: list[SnapshotInfo] = []
    for entry in sorted(snapshots_root.iterdir(), key=lambda p: p.name, reverse=True):
        if not entry.is_dir():
            continue
        manifest_path = entry / "manifest.json"
        if not manifest_path.is_file():
            continue
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        items.append(
            SnapshotInfo(
                snapshot_id=str(data.get("snapshot_id") or entry.name),
                created_at=str(data.get("created_at") or ""),
                reason=str(data.get("reason") or ""),
            )
        )
    return SnapshotListResult(snapshots=items)
