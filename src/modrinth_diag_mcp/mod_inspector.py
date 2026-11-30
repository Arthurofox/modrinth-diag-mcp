"""Mod JAR hashing, embedded metadata parsing, and Modrinth batch inspection."""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError

from modrinth_diag_mcp.instances import infer_instance_loader_and_version
from modrinth_diag_mcp.models import (
    AvailableUpdate,
    IdentifiedMod,
    InspectModsResult,
    LocalJarInfo,
    MissingDepInfo,
)
from modrinth_diag_mcp.modrinth import ModrinthClient
from modrinth_diag_mcp.security import AllowedRoots, resolve_game_dir, resolve_safe_path

_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
_BUILTIN_DEP_IDS = {
    "minecraft",
    "java",
    "fabricloader",
    "fabric-loader",
    "neoforge",
    "forge",
    "quilt_loader",
    "quilt-loader",
    "mixinextras",
}


def _norm_id(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


@dataclass
class JarMetadata:
    """Embedded mod metadata extracted from a JAR archive."""

    mod_id: str | None = None
    name: str | None = None
    version: str | None = None
    required_deps: list[str] = field(default_factory=list)


def sha512_file(path: Path) -> str:
    """Compute lowercase hex SHA-512 digest of a file in streaming chunks."""
    hasher = hashlib.sha512()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def _parse_fabric_json(raw_text: str) -> JarMetadata:
    try:
        data = json.loads(raw_text)
    except ValueError:
        cleaned = _TRAILING_COMMA_RE.sub(r"\1", raw_text)
        data = json.loads(cleaned)

    mod_id = data.get("id")
    depends = data.get("depends") or {}
    req_deps = [str(k).lower() for k in depends] if isinstance(depends, dict) else []
    return JarMetadata(
        mod_id=str(mod_id).lower() if mod_id else None,
        name=str(data.get("name")) if data.get("name") else None,
        version=str(data.get("version")) if data.get("version") else None,
        required_deps=req_deps,
    )


def _parse_neoforge_toml(raw_text: str) -> JarMetadata:
    data = tomllib.loads(raw_text)
    mods_list = data.get("mods") or []
    first = mods_list[0] if isinstance(mods_list, list) and mods_list else {}
    mod_id = first.get("modId")
    req_deps: list[str] = []

    deps_section = data.get("dependencies") or {}
    if isinstance(deps_section, dict) and mod_id and isinstance(deps_section.get(mod_id), list):
        for dep in deps_section[mod_id]:
            if not isinstance(dep, dict):
                continue
            dep_id = dep.get("modId")
            is_required = dep.get("type") == "required" or dep.get("mandatory") is True
            if dep_id and is_required:
                req_deps.append(str(dep_id).lower())

    return JarMetadata(
        mod_id=str(mod_id).lower() if mod_id else None,
        name=str(first.get("displayName")) if first.get("displayName") else None,
        version=str(first.get("version")) if first.get("version") else None,
        required_deps=req_deps,
    )


def read_jar_metadata(jar_path: Path, *, preferred_loader: str | None = None) -> JarMetadata:
    """Safely read fabric.mod.json or META-INF/neoforge.mods.toml from a JAR."""
    prefer_neoforge = preferred_loader in ("neoforge", "forge")
    try:
        with zipfile.ZipFile(jar_path, "r") as zf:
            names = set(zf.namelist())
            order = (
                ("META-INF/neoforge.mods.toml", "META-INF/mods.toml", "fabric.mod.json")
                if prefer_neoforge
                else ("fabric.mod.json", "META-INF/neoforge.mods.toml", "META-INF/mods.toml")
            )
            for entry in order:
                if entry not in names:
                    continue
                raw = zf.read(entry).decode("utf-8", errors="replace")
                if entry == "fabric.mod.json":
                    return _parse_fabric_json(raw)
                return _parse_neoforge_toml(raw)
    except (zipfile.BadZipFile, OSError, ValueError, tomllib.TOMLDecodeError):
        return JarMetadata()
    return JarMetadata()


async def inspect_instance_mods(
    instance_path: str,
    check_updates: bool,
    allowed_roots: AllowedRoots,
    client: ModrinthClient,
) -> InspectModsResult:
    """Inspect active/disabled JARs in an instance, resolve via Modrinth, and check deps/updates."""
    instance_dir = resolve_safe_path(instance_path, allowed_roots, must_exist=True)
    if not instance_dir.is_dir():
        raise ToolError(f"Instance path is not a directory: '{instance_dir}'.")

    game_dir = resolve_game_dir(instance_dir)
    mods_dir = game_dir / "mods"
    if not mods_dir.is_dir():
        return InspectModsResult(
            identified_mods=[],
            unidentified_local_jars=[],
            disabled_mods=[],
            missing_required_deps=[],
            available_updates=[],
        )

    active_jars = sorted(
        (p for p in mods_dir.iterdir() if p.is_file() and p.name.endswith(".jar")),
        key=lambda p: p.name.lower(),
    )
    disabled_mods = sorted(
        p.name for p in mods_dir.iterdir() if p.is_file() and p.name.endswith(".jar.disabled")
    )

    mc_version, loader, _ = infer_instance_loader_and_version(instance_dir)
    jar_records: list[tuple[Path, str, JarMetadata]] = []
    for jar in active_jars:
        jar_records.append((jar, sha512_file(jar), read_jar_metadata(jar, preferred_loader=loader)))

    hashes = [digest for _, digest, _ in jar_records]
    versions_by_hash = await client.get_versions_by_hashes(hashes) if hashes else {}
    project_ids = [
        str(vobj["project_id"])
        for vobj in versions_by_hash.values()
        if vobj.get("project_id")
    ]
    projects_by_id = await client.get_projects(project_ids) if project_ids else {}

    identified_mods: list[IdentifiedMod] = []
    unidentified_local_jars: list[LocalJarInfo] = []
    installed_project_ids: set[str] = set()
    installed_mod_ids: set[str] = set()

    for _, _, meta in jar_records:
        if meta.mod_id:
            installed_mod_ids.add(meta.mod_id.lower())

    for jar, digest, meta in jar_records:
        vobj = versions_by_hash.get(digest)
        if vobj is None:
            unidentified_local_jars.append(
                LocalJarInfo(
                    filename=jar.name,
                    mod_id=meta.mod_id,
                    name=meta.name,
                    version=meta.version,
                    sha512=digest,
                )
            )
            continue

        pid = str(vobj["project_id"])
        installed_project_ids.add(pid)
        proj = projects_by_id.get(pid) or {}
        slug = str(proj.get("slug") or pid)
        if slug:
            installed_mod_ids.add(slug.lower())

        client_side = str(proj.get("client_side") or "unknown")
        server_side = str(proj.get("server_side") or "unknown")
        identified_mods.append(
            IdentifiedMod(
                filename=jar.name,
                mod_id=meta.mod_id,
                name=meta.name or str(proj.get("title") or slug),
                version=meta.version or str(vobj.get("version_number") or ""),
                project_id=pid,
                slug=slug,
                version_id=str(vobj["id"]),
                sha512=digest,
                client_side=client_side,
                server_side=server_side,
            )
        )

    # Resolve candidate missing Modrinth dependency project IDs to slugs so we can:
    # 1) Avoid false positives when the dependency is installed locally (e.g. CurseForge JAR).
    # 2) Report human-readable slugs instead of opaque 8-char project IDs when available.
    installed_norm_ids = {_norm_id(mid) for mid in installed_mod_ids if mid}
    installed_jar_stems = [_norm_id(jar.stem) for jar, _, _ in jar_records]
    installed_norm_ids.update(installed_jar_stems)

    def _is_locally_installed(slug_or_id: str) -> bool:
        norm = _norm_id(slug_or_id)
        if not norm:
            return False
        if norm in installed_norm_ids:
            return True
        return len(norm) >= 4 and any(stem.startswith(norm) for stem in installed_jar_stems)

    candidate_dep_pids: list[str] = []
    for _, digest, _ in jar_records:
        vobj = versions_by_hash.get(digest)
        if vobj is None:
            continue
        for dep in vobj.get("dependencies") or []:
            dep_pid = dep.get("project_id")
            if (
                dep.get("dependency_type") == "required"
                and dep_pid
                and str(dep_pid) not in installed_project_ids
            ):
                candidate_dep_pids.append(str(dep_pid))

    dep_projects = await client.get_projects(candidate_dep_pids) if candidate_dep_pids else {}

    # Check missing required dependencies from Modrinth version payloads & embedded metadata.
    missing_deps: list[MissingDepInfo] = []
    seen_missing: set[tuple[str, str]] = set()

    for jar, digest, meta in jar_records:
        vobj = versions_by_hash.get(digest)
        if vobj is not None:
            pid = str(vobj["project_id"])
            proj = projects_by_id.get(pid) or {}
            mod_label = str(proj.get("slug") or meta.mod_id or jar.name)
            for dep in vobj.get("dependencies") or []:
                dep_pid = dep.get("project_id")
                if (
                    dep.get("dependency_type") == "required"
                    and dep_pid
                    and str(dep_pid) not in installed_project_ids
                ):
                    dep_pid_str = str(dep_pid)
                    dep_proj = dep_projects.get(dep_pid_str) or {}
                    dep_slug = str(dep_proj.get("slug") or "")
                    if dep_slug and (
                        _is_locally_installed(dep_slug)
                        or _is_locally_installed(dep_slug.removesuffix("-api"))
                    ):
                        continue
                    dep_label = dep_slug or dep_pid_str
                    key = (mod_label, dep_label)
                    if key not in seen_missing:
                        seen_missing.add(key)
                        missing_deps.append(
                            MissingDepInfo(
                                mod_name=mod_label,
                                missing_dep=dep_label,
                                source="modrinth",
                            )
                        )
        else:
            mod_label = meta.mod_id or jar.name
            for dep_id in meta.required_deps:
                if dep_id in _BUILTIN_DEP_IDS:
                    continue
                if dep_id not in installed_mod_ids and _norm_id(dep_id) not in installed_norm_ids:
                    key = (mod_label, dep_id)
                    if key not in seen_missing:
                        seen_missing.add(key)
                        missing_deps.append(
                            MissingDepInfo(
                                mod_name=mod_label,
                                missing_dep=dep_id,
                                source="metadata",
                            )
                        )

    available_updates: list[AvailableUpdate] = []
    if check_updates and identified_mods:
        loaders = [loader] if loader else []
        game_versions = [mc_version] if mc_version else []
        updates_map = await client.get_updates_by_hashes(
            [m.sha512 for m in identified_mods],
            loaders=loaders,
            game_versions=game_versions,
        )
        for mod in identified_mods:
            latest = updates_map.get(mod.sha512)
            if latest is None:
                continue
            latest_vid = str(latest["id"])
            if latest_vid != mod.version_id:
                available_updates.append(
                    AvailableUpdate(
                        filename=mod.filename,
                        project_id=mod.project_id,
                        slug=mod.slug,
                        current_version=mod.version or mod.version_id,
                        latest_version=str(latest.get("version_number") or latest_vid),
                        latest_version_id=latest_vid,
                    )
                )

    client_only_mods = sorted(
        m.filename for m in identified_mods if m.server_side == "unsupported"
    )

    return InspectModsResult(
        identified_mods=identified_mods,
        unidentified_local_jars=unidentified_local_jars,
        disabled_mods=disabled_mods,
        missing_required_deps=missing_deps,
        available_updates=available_updates,
        client_only_mods=client_only_mods,
    )
