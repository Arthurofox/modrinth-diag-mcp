"""Safe config file reader (with pagination) and snapshot-guarded mod mutations."""

from __future__ import annotations

import difflib
import json
import os
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from modrinth_diag_mcp.instances import infer_instance_loader_and_version
from modrinth_diag_mcp.mod_inspector import read_jar_metadata, sha512_file
from modrinth_diag_mcp.models import (
    AppliedAction,
    EditConfigResult,
    ModAction,
    ModConfigResult,
    ModifyModsResult,
)
from modrinth_diag_mcp.modrinth import ModrinthClient
from modrinth_diag_mcp.security import (
    AllowedRoots,
    resolve_game_dir,
    resolve_inside_dir,
    resolve_safe_path,
)
from modrinth_diag_mcp.snapshots import create_snapshot

_MAX_CONFIG_BYTES = 15 * 1024
_ALLOWED_CONFIG_EXTS: dict[str, str] = {
    ".toml": "toml",
    ".json": "json",
    ".json5": "json5",
    ".properties": "properties",
    ".cfg": "cfg",
    ".txt": "text",
    ".yaml": "yaml",
    ".yml": "yaml",
}


def read_mod_config(
    instance_path: str,
    config_filename: str,
    allowed_roots: AllowedRoots,
    *,
    start_line: int = 1,
    end_line: int | None = None,
) -> ModConfigResult:
    """Safely read a mod config file inside <game_dir>/config/ with 15KB line-range pagination."""
    if start_line < 1:
        raise ToolError("start_line must be >= 1.")
    if end_line is not None and end_line < start_line:
        raise ToolError("end_line must be >= start_line.")

    instance_dir = resolve_safe_path(instance_path, allowed_roots, must_exist=True)
    config_dir = resolve_game_dir(instance_dir) / "config"
    if not config_dir.is_dir():
        raise ToolError(f"No config/ directory found in '{instance_dir}'.")

    target = resolve_inside_dir(config_dir, config_filename, must_exist=True)
    if not target.is_file():
        raise ToolError(f"Config target is not a file: '{target}'.")

    ext = target.suffix.lower()
    if ext not in _ALLOWED_CONFIG_EXTS:
        allowed = ", ".join(sorted(_ALLOWED_CONFIG_EXTS))
        raise ToolError(f"Unsupported config extension '{ext}'. Allowed: {allowed}.")

    raw_text = target.read_text(encoding="utf-8", errors="replace")
    all_lines = raw_text.splitlines()
    total_lines = len(all_lines)
    if total_lines == 0:
        return ModConfigResult(
            path=str(target),
            format=_ALLOWED_CONFIG_EXTS[ext],
            content="",
            truncated=False,
            total_lines=0,
            returned_start_line=1,
            returned_end_line=0,
            next_start_line=None,
        )

    if start_line > total_lines:
        raise ToolError(f"start_line ({start_line}) exceeds total lines ({total_lines}).")

    stop = min(end_line, total_lines) if end_line is not None else total_lines
    selected: list[str] = []
    byte_count = 0
    truncated = False
    actual_end = start_line - 1

    for idx in range(start_line - 1, stop):
        line = all_lines[idx]
        addition = len(line.encode("utf-8")) + (1 if selected else 0)
        if selected and (byte_count + addition) > _MAX_CONFIG_BYTES:
            truncated = True
            break
        if not selected and addition > _MAX_CONFIG_BYTES:
            # Single massive line: hard-slice bytes cleanly without breaking UTF-8.
            clipped = line.encode("utf-8")[:_MAX_CONFIG_BYTES].decode("utf-8", errors="ignore")
            selected.append(clipped)
            actual_end = idx + 1
            truncated = idx + 1 < stop
            break
        selected.append(line)
        byte_count += addition
        actual_end = idx + 1

    if stop < total_lines and not truncated:
        # Caller requested a bounded end_line before EOF; expose next_start_line for convenience.
        next_line: int | None = actual_end + 1
    elif truncated:
        next_line = actual_end + 1
    else:
        next_line = None

    return ModConfigResult(
        path=str(target),
        format=_ALLOWED_CONFIG_EXTS[ext],
        content="\n".join(selected),
        truncated=truncated or (stop < total_lines),
        total_lines=total_lines,
        returned_start_line=start_line,
        returned_end_line=actual_end,
        next_start_line=next_line,
    )


def _validate_config_syntax(ext: str, content: str, filename: str) -> None:
    if ext == ".json":
        try:
            json.loads(content)
        except ValueError as exc:
            raise ToolError(f"Invalid JSON syntax for '{filename}': {exc}") from exc
    elif ext == ".toml":
        try:
            tomllib.loads(content)
        except tomllib.TOMLDecodeError as exc:
            raise ToolError(f"Invalid TOML syntax for '{filename}': {exc}") from exc


def edit_mod_config(
    instance_path: str,
    config_filename: str,
    new_content: str,
    dry_run: bool,
    allowed_roots: AllowedRoots,
) -> EditConfigResult:
    """Safely update a config file inside <game_dir>/config/ with syntax check and auto-snapshot."""
    instance_dir = resolve_safe_path(instance_path, allowed_roots, must_exist=True)
    if not instance_dir.is_dir():
        raise ToolError(f"Instance path is not a directory: '{instance_dir}'.")

    config_dir = resolve_game_dir(instance_dir) / "config"
    target = resolve_inside_dir(config_dir, config_filename, must_exist=False)
    if target.exists() and not target.is_file():
        raise ToolError(f"Config target is not a regular file: '{target}'.")

    ext = target.suffix.lower()
    if ext not in _ALLOWED_CONFIG_EXTS:
        allowed = ", ".join(sorted(_ALLOWED_CONFIG_EXTS))
        raise ToolError(f"Unsupported config extension '{ext}'. Allowed: {allowed}.")

    _validate_config_syntax(ext, new_content, config_filename)

    old_content = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
    diff_lines = list(
        difflib.unified_diff(
            old_content.splitlines(),
            new_content.splitlines(),
            fromfile=f"a/{config_filename}",
            tofile=f"b/{config_filename}",
            lineterm="",
        )
    )
    preview_diff = "\n".join(diff_lines)
    if len(preview_diff) > 8192:
        preview_diff = preview_diff[:8192] + "\n... (diff truncated)"

    encoded = new_content.encode("utf-8")
    if dry_run:
        return EditConfigResult(
            path=str(target),
            format=_ALLOWED_CONFIG_EXTS[ext],
            snapshot_id="dry-run",
            dry_run=True,
            preview_diff=preview_diff or "(no changes)",
            bytes_written=0,
        )

    snapshot_id = create_snapshot(instance_dir, reason=f"edit_mod_config:{config_filename}")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".cfg-", suffix=".tmp", dir=target.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_bytes(encoded)
        tmp_path.replace(target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    return EditConfigResult(
        path=str(target),
        format=_ALLOWED_CONFIG_EXTS[ext],
        snapshot_id=snapshot_id,
        dry_run=False,
        preview_diff=preview_diff or "(no changes)",
        bytes_written=len(encoded),
    )


def _ensure_safe_filename(name: str) -> str:
    if not name or "/" in name or "\\" in name or "\x00" in name or name in (".", ".."):
        raise ToolError(f"Unsafe filename returned from Modrinth: '{name}'.")
    return name


def _pick_primary_file(version_obj: dict[str, Any]) -> tuple[str, str, str | None]:
    files = version_obj.get("files") or []
    if not files:
        raise ToolError(f"Modrinth version '{version_obj.get('id')}' has no downloadable files.")
    primary = next((f for f in files if f.get("primary")), files[0])
    url = str(primary.get("url") or "")
    filename = _ensure_safe_filename(str(primary.get("filename") or ""))
    sha512 = (primary.get("hashes") or {}).get("sha512")
    return url, filename, str(sha512).lower() if sha512 else None


def _find_local_jar(
    mods_dir: Path,
    target: str,
    *,
    include_active: bool,
    include_disabled: bool,
    slug_to_file: dict[str, Path] | None = None,
) -> Path | None:
    needle = target.strip()
    if "/" in needle or "\\" in needle or "\x00" in needle:
        raise ToolError(f"Mod target must be a filename, mod ID, or slug (no path separators): '{target}'.")

    needle_lower = needle.lower()
    if slug_to_file and needle_lower in slug_to_file:
        cand = slug_to_file[needle_lower]
        if cand.exists():
            return cand

    candidates: list[Path] = []
    if mods_dir.is_dir():
        for entry in sorted(mods_dir.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_file():
                continue
            if (include_active and entry.name.endswith(".jar")) or (
                include_disabled and entry.name.endswith(".jar.disabled")
            ):
                candidates.append(entry)

    # 1. Exact filename or stem match.
    for entry in candidates:
        base_name = entry.name.removesuffix(".disabled")
        if entry.name.lower() == needle_lower or base_name.lower() == needle_lower:
            return entry
        if Path(base_name).stem.lower() == needle_lower:
            return entry

    # 2. Embedded mod_id match.
    for entry in candidates:
        meta = read_jar_metadata(entry)
        if meta.mod_id and meta.mod_id.lower() == needle_lower:
            return entry

    return None


@dataclass
class _PlannedOp:
    action: ModAction
    detail: str
    src_path: Path | None = None
    dest_path: Path | None = None
    download_url: str | None = None
    expected_sha512: str | None = None
    remove_old_path: Path | None = None


async def _resolve_target_version(
    client: ModrinthClient,
    project_or_slug: str,
    version_id: str | None,
    mc_version: str | None,
    loader: str | None,
) -> dict[str, Any]:
    if version_id:
        return await client.get_version(version_id)
    versions = await client.get_project_versions(
        project_or_slug,
        mc_version=mc_version,
        loader=loader,
    )
    if not versions.versions:
        raise ToolError(
            f"No Modrinth version found for '{project_or_slug}' "
            f"(mc_version={mc_version or 'any'}, loader={loader or 'any'})."
        )
    return await client.get_version(versions.versions[0].version_id)


async def modify_instance_mods(
    instance_path: str,
    actions: list[ModAction],
    dry_run: bool,
    allowed_roots: AllowedRoots,
    client: ModrinthClient,
    *,
    include_required_deps: bool = True,
) -> ModifyModsResult:
    """Apply or dry-run install/update/disable/enable/remove actions with automatic snapshots."""
    if not actions:
        raise ToolError("Parameter 'actions' must contain at least one mod action.")

    instance_dir = resolve_safe_path(instance_path, allowed_roots, must_exist=True)
    if not instance_dir.is_dir():
        raise ToolError(f"Instance path is not a directory: '{instance_dir}'.")

    game_dir = resolve_game_dir(instance_dir)
    mods_dir = game_dir / "mods"
    mc_version, loader, _ = infer_instance_loader_and_version(instance_dir)
    warnings: list[str] = []

    if (mc_version is None or loader is None) and any(
        a.op in ("install", "update") and not a.version_id for a in actions
    ):
        warnings.append(
            "Could not auto-detect mc_version/loader from instance metadata; selecting latest unfiltered Modrinth version."
        )

    # Pre-resolve Modrinth slugs & installed project IDs for installed active JARs when needed.
    slug_to_file: dict[str, Path] = {}
    installed_project_ids: set[str] = set()
    need_hash_scan = any(
        a.op == "update" or (a.op == "install" and include_required_deps) for a in actions
    )
    if need_hash_scan and mods_dir.is_dir():
        active_jars = [p for p in mods_dir.iterdir() if p.is_file() and p.name.endswith(".jar")]
        if active_jars:
            digest_to_path = {sha512_file(p): p for p in active_jars}
            ver_map = await client.get_versions_by_hashes(list(digest_to_path.keys()))
            pids = [str(v["project_id"]) for v in ver_map.values() if v.get("project_id")]
            installed_project_ids.update(pids)
            projs = await client.get_projects(pids) if pids else {}
            for digest, vobj in ver_map.items():
                proj = projs.get(str(vobj["project_id"])) or {}
                slug = proj.get("slug")
                if slug:
                    slug_to_file[str(slug).lower()] = digest_to_path[digest]

    planned: list[_PlannedOp] = []
    queued_install_pids: set[str] = set()
    for act in actions:
        if act.op == "disable":
            src = _find_local_jar(mods_dir, act.target, include_active=True, include_disabled=False)
            if src is None:
                raise ToolError(f"Cannot disable '{act.target}': active .jar not found in '{mods_dir}'.")
            dst = src.with_name(src.name + ".disabled")
            planned.append(_PlannedOp(act, f"Disable {src.name} -> {dst.name}", src_path=src, dest_path=dst))

        elif act.op == "enable":
            src = _find_local_jar(mods_dir, act.target, include_active=False, include_disabled=True)
            if src is None:
                raise ToolError(f"Cannot enable '{act.target}': .jar.disabled not found in '{mods_dir}'.")
            dst = src.with_name(src.name[: -len(".disabled")])
            planned.append(_PlannedOp(act, f"Enable {src.name} -> {dst.name}", src_path=src, dest_path=dst))

        elif act.op == "remove":
            src = _find_local_jar(mods_dir, act.target, include_active=True, include_disabled=True)
            if src is None:
                raise ToolError(f"Cannot remove '{act.target}': mod file not found in '{mods_dir}'.")
            planned.append(_PlannedOp(act, f"Remove {src.name}", remove_old_path=src))

        elif act.op == "install":
            vobj = await _resolve_target_version(client, act.target, act.version_id, mc_version, loader)
            url, filename, digest = _pick_primary_file(vobj)
            dst = resolve_inside_dir(mods_dir, filename)
            if dst.exists():
                warnings.append(f"'{filename}' already exists and will be overwritten.")
            if vobj.get("project_id"):
                queued_install_pids.add(str(vobj["project_id"]))
            planned.append(
                _PlannedOp(
                    act,
                    f"Install {filename} (version {vobj.get('version_number')}, id {vobj.get('id')})",
                    dest_path=dst,
                    download_url=url,
                    expected_sha512=digest,
                )
            )
            if include_required_deps:
                for dep in vobj.get("dependencies") or []:
                    dep_pid = dep.get("project_id")
                    if dep.get("dependency_type") != "required" or not dep_pid:
                        continue
                    dep_pid_str = str(dep_pid)
                    if dep_pid_str in installed_project_ids or dep_pid_str in queued_install_pids:
                        continue
                    try:
                        dep_ver = await _resolve_target_version(
                            client, dep_pid_str, dep.get("version_id"), mc_version, loader
                        )
                        dep_url, dep_file, dep_sha = _pick_primary_file(dep_ver)
                        dep_dst = resolve_inside_dir(mods_dir, dep_file)
                        queued_install_pids.add(dep_pid_str)
                        planned.append(
                            _PlannedOp(
                                ModAction(
                                    op="install",
                                    target=dep_pid_str,
                                    version_id=str(dep_ver.get("id")),
                                ),
                                f"Install required dependency {dep_file} (for {act.target}, version {dep_ver.get('version_number')})",
                                dest_path=dep_dst,
                                download_url=dep_url,
                                expected_sha512=dep_sha,
                            )
                        )
                    except ToolError as exc:
                        warnings.append(
                            f"Could not auto-resolve required dependency '{dep_pid_str}' for '{act.target}': {exc}"
                        )

        elif act.op == "update":
            existing = _find_local_jar(
                mods_dir,
                act.target,
                include_active=True,
                include_disabled=False,
                slug_to_file=slug_to_file,
            )
            if existing is None:
                raise ToolError(f"Cannot update '{act.target}': installed active .jar not found in '{mods_dir}'.")

            project_key = act.target
            for slug, p in slug_to_file.items():
                if p == existing:
                    project_key = slug
                    break
            else:
                ver_map = await client.get_versions_by_hashes([sha512_file(existing)])
                if ver_map:
                    project_key = str(next(iter(ver_map.values()))["project_id"])

            vobj = await _resolve_target_version(client, project_key, act.version_id, mc_version, loader)
            url, filename, digest = _pick_primary_file(vobj)
            dst = resolve_inside_dir(mods_dir, filename)
            planned.append(
                _PlannedOp(
                    act,
                    f"Update {existing.name} -> {filename} (version {vobj.get('version_number')})",
                    dest_path=dst,
                    download_url=url,
                    expected_sha512=digest,
                    remove_old_path=existing if existing != dst else None,
                )
            )

    applied_summaries = [
        AppliedAction(op=p.action.op, target=p.action.target, detail=p.detail)
        for p in planned
    ]

    if dry_run:
        return ModifyModsResult(
            snapshot_id="dry-run",
            applied_actions=applied_summaries,
            warnings=warnings,
            dry_run=True,
        )

    snapshot_id = create_snapshot(instance_dir, reason="modify_instance_mods")
    mods_dir.mkdir(parents=True, exist_ok=True)

    for p in planned:
        if p.action.op in ("disable", "enable"):
            assert p.src_path is not None and p.dest_path is not None
            p.src_path.replace(p.dest_path)
        elif p.action.op == "remove":
            assert p.remove_old_path is not None
            p.remove_old_path.unlink()
        elif p.action.op == "install":
            assert p.download_url is not None and p.dest_path is not None
            await client.download_verified_file(p.download_url, p.expected_sha512, p.dest_path)
        elif p.action.op == "update":
            assert p.download_url is not None and p.dest_path is not None
            await client.download_verified_file(p.download_url, p.expected_sha512, p.dest_path)
            if p.remove_old_path is not None and p.remove_old_path.exists():
                p.remove_old_path.unlink()

    return ModifyModsResult(
        snapshot_id=snapshot_id,
        applied_actions=applied_summaries,
        warnings=warnings,
        dry_run=False,
    )
