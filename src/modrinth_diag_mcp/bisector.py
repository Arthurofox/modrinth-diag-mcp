"""Stateful binary-search crash bisector with snapshot safety and pinned library mods."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver.exceptions import ToolError

from modrinth_diag_mcp.mod_inspector import read_jar_metadata
from modrinth_diag_mcp.models import BisectResult
from modrinth_diag_mcp.security import AllowedRoots, resolve_game_dir, resolve_safe_path
from modrinth_diag_mcp.snapshots import create_snapshot, restore_snapshot

_BISECT_STATE_FILE = ".modrinth-mcp-bisect.json"


def _sync_mods(mods_dir: Path, original_active: list[str], enabled_set: set[str]) -> None:
    """Ensure exact enabled/disabled state for every JAR tracked at bisect start."""
    for filename in original_active:
        active_path = mods_dir / filename
        disabled_path = mods_dir / f"{filename}.disabled"
        want_enabled = filename in enabled_set

        if want_enabled:
            if not active_path.exists() and disabled_path.exists():
                disabled_path.replace(active_path)
        else:
            if active_path.exists() and not disabled_path.exists():
                active_path.replace(disabled_path)


def _match_pinned(active_jars: list[Path], pinned_library_mods: list[str]) -> list[str]:
    if not pinned_library_mods:
        return []
    needles = {item.strip().lower() for item in pinned_library_mods if item.strip()}
    pinned: list[str] = []
    for jar in active_jars:
        stem = jar.stem.lower()
        name_lower = jar.name.lower()
        meta = read_jar_metadata(jar)
        mod_id = meta.mod_id.lower() if meta.mod_id else ""
        if name_lower in needles or stem in needles or (mod_id and mod_id in needles):
            pinned.append(jar.name)
    return pinned


def _load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.is_file():
        raise ToolError("No active bisect session found for this instance; call action='start' first.")
    try:
        return json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ToolError(f"Corrupt bisect state file '{state_path}': {exc}") from exc


def bisect_crash(
    instance_path: str,
    action: Literal["start", "report_crashed", "report_worked", "abort"],
    pinned_library_mods: list[str],
    allowed_roots: AllowedRoots,
) -> BisectResult:
    """Manage stateful O(log n) binary search across mods/ to isolate a crashing mod."""
    instance_dir = resolve_safe_path(instance_path, allowed_roots, must_exist=True)
    if not instance_dir.is_dir():
        raise ToolError(f"Instance path is not a directory: '{instance_dir}'.")

    game_dir = resolve_game_dir(instance_dir)
    mods_dir = game_dir / "mods"
    state_path = instance_dir / _BISECT_STATE_FILE

    if action == "start":
        if state_path.exists():
            raise ToolError(
                "A bisect session is already active for this instance; report results or abort first."
            )
        if not mods_dir.is_dir():
            raise ToolError(f"No mods/ directory found in '{game_dir}'.")

        active_jars = sorted(
            (p for p in mods_dir.iterdir() if p.is_file() and p.name.endswith(".jar")),
            key=lambda p: p.name.lower(),
        )
        original_active = [p.name for p in active_jars]
        pinned = _match_pinned(active_jars, pinned_library_mods)
        pinned_set = set(pinned)
        suspects = [name for name in original_active if name not in pinned_set]

        if not suspects:
            raise ToolError("No unpinned active mods remain to bisect.")

        if len(suspects) == 1:
            return BisectResult(
                step=0,
                remaining_suspects=1,
                current_disabled_batch=[],
                culprit_found=suspects[0],
            )

        snapshot_id = create_snapshot(instance_dir, reason="bisect_crash")
        mid = len(suspects) // 2
        keep_half = suspects[:mid]
        disabled_half = suspects[mid:]

        _sync_mods(mods_dir, original_active, pinned_set | set(keep_half))

        state = {
            "snapshot_id": snapshot_id,
            "step": 1,
            "original_active": original_active,
            "pinned": pinned,
            "suspects": suspects,
            "keep_half": keep_half,
            "disabled_half": disabled_half,
        }
        state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
        return BisectResult(
            step=1,
            remaining_suspects=len(suspects),
            current_disabled_batch=disabled_half,
            culprit_found=None,
        )

    state = _load_state(state_path)

    if action == "abort":
        restore_snapshot(instance_dir, str(state["snapshot_id"]))
        state_path.unlink(missing_ok=True)
        return BisectResult(
            step=int(state["step"]),
            remaining_suspects=0,
            current_disabled_batch=[],
            culprit_found=None,
        )

    if action not in ("report_crashed", "report_worked"):
        raise ToolError(f"Unsupported bisect action '{action}'.")

    next_suspects: list[str] = (
        list(state["keep_half"]) if action == "report_crashed" else list(state["disabled_half"])
    )
    next_step = int(state["step"]) + 1

    if len(next_suspects) == 1:
        culprit = next_suspects[0]
        restore_snapshot(instance_dir, str(state["snapshot_id"]))
        state_path.unlink(missing_ok=True)
        return BisectResult(
            step=next_step,
            remaining_suspects=1,
            current_disabled_batch=[],
            culprit_found=culprit,
        )

    mid = len(next_suspects) // 2
    keep_half = next_suspects[:mid]
    disabled_half = next_suspects[mid:]
    pinned_set = set(state["pinned"])
    original_active = list(state["original_active"])

    _sync_mods(mods_dir, original_active, pinned_set | set(keep_half))

    state["step"] = next_step
    state["suspects"] = next_suspects
    state["keep_half"] = keep_half
    state["disabled_half"] = disabled_half
    state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

    return BisectResult(
        step=next_step,
        remaining_suspects=len(next_suspects),
        current_disabled_batch=disabled_half,
        culprit_found=None,
    )
