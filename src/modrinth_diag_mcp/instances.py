"""Local Minecraft instance discovery for Prism Launcher, Modrinth App, and vanilla."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Literal

from modrinth_diag_mcp.models import InstanceInfo
from modrinth_diag_mcp.security import AllowedRoots, resolve_game_dir, resolve_safe_path

_PRISM_LOADERS: dict[str, str] = {
    "net.fabricmc.fabric-loader": "fabric",
    "net.neoforged": "neoforge",
    "net.minecraftforge": "forge",
    "org.quiltmc.quilt-loader": "quilt",
}


def _count_active_jars(game_dir: Path) -> int:
    mods_dir = game_dir / "mods"
    if not mods_dir.is_dir():
        return 0
    return sum(1 for p in mods_dir.iterdir() if p.is_file() and p.name.endswith(".jar"))


def _parse_instance_cfg(cfg_path: Path) -> str | None:
    try:
        for line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("name="):
                return line.split("=", 1)[1].strip() or None
    except OSError:
        pass
    return None


def _detect_prism(instance_dir: Path) -> InstanceInfo | None:
    pack_path = instance_dir / "mmc-pack.json"
    cfg_path = instance_dir / "instance.cfg"
    if not pack_path.is_file() and not cfg_path.is_file():
        return None

    name = _parse_instance_cfg(cfg_path) or instance_dir.name
    mc_version = "unknown"
    loader = "vanilla"
    loader_version = "unknown"

    if pack_path.is_file():
        try:
            pack = json.loads(pack_path.read_text(encoding="utf-8"))
            for comp in pack.get("components") or []:
                uid = str(comp.get("uid") or "")
                ver = str(comp.get("version") or "unknown")
                if uid == "net.minecraft":
                    mc_version = ver
                elif uid in _PRISM_LOADERS:
                    loader = _PRISM_LOADERS[uid]
                    loader_version = ver
        except (OSError, ValueError):
            pass

    game_dir = resolve_game_dir(instance_dir)
    return InstanceInfo(
        name=name,
        path=str(instance_dir.resolve()),
        launcher_type="prism",
        mc_version=mc_version,
        loader=loader,
        loader_version=loader_version,
        mod_count=_count_active_jars(game_dir),
    )


def _detect_modrinth_profile_json(instance_dir: Path) -> InstanceInfo | None:
    profile_path = instance_dir / "profile.json"
    if not profile_path.is_file():
        return None
    try:
        data = json.loads(profile_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None

    mc_version = str(data.get("game_version") or data.get("minecraft_version") or "unknown")
    loader = str(data.get("loader") or data.get("mod_loader") or "vanilla").lower()
    loader_version = str(data.get("loader_version") or "unknown")
    name = str(data.get("name") or instance_dir.name)
    game_dir = resolve_game_dir(instance_dir)

    return InstanceInfo(
        name=name,
        path=str(instance_dir.resolve()),
        launcher_type="modrinth",
        mc_version=mc_version,
        loader=loader,
        loader_version=loader_version,
        mod_count=_count_active_jars(game_dir),
    )


def _detect_vanilla(instance_dir: Path) -> InstanceInfo | None:
    profiles_path = instance_dir / "launcher_profiles.json"
    has_versions = (instance_dir / "versions").is_dir()
    has_mods = (instance_dir / "mods").is_dir()
    if not profiles_path.is_file() and not (has_versions and has_mods):
        return None

    mc_version = "unknown"
    name = instance_dir.name
    if profiles_path.is_file():
        try:
            data = json.loads(profiles_path.read_text(encoding="utf-8"))
            profiles = data.get("profiles") or {}
            if isinstance(profiles, dict) and profiles:
                first_prof = next(iter(profiles.values()))
                if isinstance(first_prof, dict):
                    mc_version = str(first_prof.get("lastVersionId") or "unknown")
                    name = str(first_prof.get("name") or name)
        except (OSError, ValueError):
            pass

    return InstanceInfo(
        name=name,
        path=str(instance_dir.resolve()),
        launcher_type="vanilla",
        mc_version=mc_version,
        loader="vanilla",
        loader_version="unknown",
        mod_count=_count_active_jars(instance_dir),
    )


def _detect_curseforge(instance_dir: Path) -> InstanceInfo | None:
    cf_path = instance_dir / "minecraftinstance.json"
    if not cf_path.is_file():
        return None
    try:
        data = json.loads(cf_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None

    name = str(data.get("name") or instance_dir.name)
    mc_version = str(data.get("gameVersion") or "unknown")
    loader = "vanilla"
    loader_version = "unknown"
    base_loader = data.get("baseModLoader") or {}
    if isinstance(base_loader, dict):
        loader_name = str(base_loader.get("name") or "").lower()
        for candidate in ("neoforge", "fabric", "forge", "quilt"):
            if candidate in loader_name:
                loader = candidate
                break
        if base_loader.get("forgeVersion"):
            loader_version = str(base_loader["forgeVersion"])
        elif loader != "vanilla" and loader_name.startswith(f"{loader}-"):
            loader_version = loader_name.removeprefix(f"{loader}-")

    return InstanceInfo(
        name=name,
        path=str(instance_dir.resolve()),
        launcher_type="curseforge",
        mc_version=mc_version,
        loader=loader,
        loader_version=loader_version,
        mod_count=_count_active_jars(instance_dir),
    )


def _detect_atlauncher(instance_dir: Path) -> InstanceInfo | None:
    atl_path = instance_dir / "instance.json"
    if not atl_path.is_file():
        return None
    try:
        data = json.loads(atl_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None

    launcher_block = data.get("launcher") or {}
    name = str(launcher_block.get("name") or data.get("name") or instance_dir.name)
    mc_version = str(
        data.get("id")
        or data.get("inheritsFrom")
        or data.get("minecraft")
        or data.get("gameVersion")
        or launcher_block.get("minecraft")
        or "unknown"
    )
    loader = "vanilla"
    loader_version = "unknown"
    loader_block = launcher_block.get("loaderVersion")
    if isinstance(loader_block, dict) and loader_block.get("type"):
        loader = str(loader_block["type"]).lower()
        loader_version = str(loader_block.get("version") or "unknown")
    elif data.get("loader"):
        loader = str(data["loader"]).lower()
        loader_version = str(data.get("loaderVersion") or loader_block or "unknown")

    return InstanceInfo(
        name=name,
        path=str(instance_dir.resolve()),
        launcher_type="atlauncher",
        mc_version=mc_version,
        loader=loader,
        loader_version=loader_version,
        mod_count=_count_active_jars(instance_dir),
    )


def detect_instance_metadata(instance_dir: Path) -> InstanceInfo | None:
    """Detect launcher type and Minecraft/loader metadata for a single instance directory."""
    if not instance_dir.is_dir():
        return None
    for detector in (
        _detect_prism,
        _detect_modrinth_profile_json,
        _detect_modrinth_from_parent_db,
        _detect_curseforge,
        _detect_atlauncher,
        _detect_vanilla,
    ):
        info = detector(instance_dir)
        if info is not None:
            return info
    return None


def _detect_modrinth_from_parent_db(instance_dir: Path) -> InstanceInfo | None:
    if instance_dir.parent.name != "profiles":
        return None
    root = instance_dir.parent.parent
    if not (root / "app.db").is_file():
        return None
    resolved = str(instance_dir.resolve())
    for info in _scan_modrinth_app_db(root):
        if info.path == resolved:
            return info
    return None


def _scan_modrinth_app_db(root: Path) -> list[InstanceInfo]:
    db_path = root / "app.db"
    if not db_path.is_file():
        return []
    profiles_dir = root / "profiles"
    if not profiles_dir.is_dir():
        return []

    found: list[InstanceInfo] = []
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

        rows: list[dict[str, Any]] = []
        if "instances" in tables and "instance_content_sets" in tables:
            query = """
                SELECT i.path, i.name, cs.game_version, cs.loader, cs.loader_version
                FROM instances i
                LEFT JOIN instance_content_sets cs ON cs.id = i.applied_content_set_id
            """
            rows = [dict(r) for r in conn.execute(query).fetchall()]
        elif "profiles" in tables:
            rows = [dict(r) for r in conn.execute("SELECT * FROM profiles").fetchall()]
        else:
            return []

        for data in rows:
            rel_path = str(data.get("path") or "").strip()
            if not rel_path:
                continue
            inst_dir = (profiles_dir / rel_path).resolve(strict=False)
            if not inst_dir.is_relative_to(profiles_dir.resolve()) or not inst_dir.is_dir():
                continue
            loader_raw = data.get("loader") or data.get("mod_loader") or "vanilla"
            found.append(
                InstanceInfo(
                    name=str(data.get("name") or inst_dir.name),
                    path=str(inst_dir),
                    launcher_type="modrinth",
                    mc_version=str(data.get("game_version") or "unknown"),
                    loader=str(loader_raw).lower(),
                    loader_version=str(
                        data.get("loader_version") or data.get("mod_loader_version") or "unknown"
                    ),
                    mod_count=_count_active_jars(resolve_game_dir(inst_dir)),
                )
            )
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            conn.close()
    return found


def _scan_root(root: Path) -> list[InstanceInfo]:
    results: list[InstanceInfo] = []
    if not root.exists() or not root.is_dir():
        return results

    # 1. Check if root itself is an instance (e.g. vanilla .minecraft or direct instance path).
    direct = detect_instance_metadata(root)
    if direct is not None:
        results.append(direct)

    # 2. Check Modrinth App app.db if present.
    results.extend(_scan_modrinth_app_db(root))

    # 3. Scan immediate subdirectories and <root>/profiles/* for launcher instances.
    candidate_dirs: list[Path] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        candidate_dirs.append(child)
        if child.name == "profiles":
            candidate_dirs.extend(
                sub for sub in sorted(child.iterdir()) if sub.is_dir() and not sub.name.startswith(".")
            )

    for cand in candidate_dirs:
        info = detect_instance_metadata(cand)
        if info is not None:
            results.append(info)

    return results


def discover_instances(
    launcher_root: str | None,
    allowed_roots: AllowedRoots,
) -> list[InstanceInfo]:
    """Auto-discover Prism, Modrinth App, and vanilla Minecraft instances safely."""
    roots_to_scan: list[Path]
    if launcher_root:
        roots_to_scan = [resolve_safe_path(launcher_root, allowed_roots, must_exist=True)]
    else:
        roots_to_scan = list(allowed_roots.roots)

    deduped: dict[str, InstanceInfo] = {}
    for root in roots_to_scan:
        for info in _scan_root(root):
            # Prefer richer metadata if the same instance was found both via app.db and profile.json.
            if info.path not in deduped or (
                deduped[info.path].mc_version == "unknown" and info.mc_version != "unknown"
            ):
                deduped[info.path] = info
    return list(deduped.values())


def infer_instance_loader_and_version(
    instance_dir: Path,
) -> tuple[str | None, str | None, Literal["prism", "modrinth", "vanilla", "curseforge", "atlauncher"]]:
    """Return (mc_version, loader, launcher_type) for an instance directory if detectable."""
    info = detect_instance_metadata(instance_dir)
    if info is None:
        return None, None, "vanilla"
    mc_ver = None if info.mc_version == "unknown" else info.mc_version
    loader = None if info.loader in ("unknown", "vanilla") else info.loader
    return mc_ver, loader, info.launcher_type
