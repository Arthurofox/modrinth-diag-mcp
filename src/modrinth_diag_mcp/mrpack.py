"""Inspect and export Modrinth .mrpack modpack archives safely."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from modrinth_diag_mcp.instances import detect_instance_metadata
from modrinth_diag_mcp.models import MrpackExportResult, MrpackInspectResult, MrpackModEntry
from modrinth_diag_mcp.modrinth import ModrinthClient
from modrinth_diag_mcp.security import AllowedRoots, resolve_game_dir, resolve_safe_path

_MAX_INDEX_BYTES = 10 * 1024 * 1024
_LOADER_DEP_KEYS: dict[str, str] = {
    "fabric-loader": "fabric",
    "neoforge": "neoforge",
    "forge": "forge",
    "quilt-loader": "quilt",
}
_LOADER_TO_DEP_KEY: dict[str, str] = {v: k for k, v in _LOADER_DEP_KEYS.items()}


def _file_hashes(path: Path) -> tuple[str, str, int]:
    h1 = hashlib.sha1()
    h512 = hashlib.sha512()
    size = 0
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            h1.update(chunk)
            h512.update(chunk)
            size += len(chunk)
    return h1.hexdigest().lower(), h512.hexdigest().lower(), size


def inspect_mrpack(mrpack_path: str, allowed_roots: AllowedRoots) -> MrpackInspectResult:
    """Inspect a local .mrpack zip archive without extracting or installing it."""
    path = resolve_safe_path(mrpack_path, allowed_roots, must_exist=True)
    if not path.is_file():
        raise ToolError(f"mrpack path is not a regular file: '{path}'.")

    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = zf.namelist()
            if "modrinth.index.json" not in names:
                raise ToolError(f"'{path.name}' is not a valid .mrpack (missing modrinth.index.json).")
            info = zf.getinfo("modrinth.index.json")
            if info.file_size > _MAX_INDEX_BYTES:
                raise ToolError("modrinth.index.json exceeds 10 MB safety limit.")
            index = json.loads(zf.read("modrinth.index.json").decode("utf-8"))
            overrides_count = sum(
                1
                for n in names
                if (n.startswith(("overrides/", "client-overrides/", "server-overrides/")) and not n.endswith("/"))
            )
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise ToolError(f"Failed to read .mrpack '{path}': {exc}") from exc

    deps = index.get("dependencies") or {}
    mc_version = str(deps.get("minecraft") or "unknown")
    loader = "vanilla"
    loader_version = "unknown"
    for dep_key, loader_name in _LOADER_DEP_KEYS.items():
        if dep_key in deps:
            loader = loader_name
            loader_version = str(deps[dep_key])
            break

    mods: list[MrpackModEntry] = []
    client_only = 0
    server_only = 0
    for fobj in index.get("files") or []:
        rel_path = str(fobj.get("path") or "")
        env = fobj.get("env") or {}
        env_client = str(env.get("client") or "required")
        env_server = str(env.get("server") or "required")
        if env_server == "unsupported":
            client_only += 1
        elif env_client == "unsupported":
            server_only += 1
        hashes = fobj.get("hashes") or {}
        mods.append(
            MrpackModEntry(
                path=rel_path,
                filename=Path(rel_path).name,
                sha1=str(hashes["sha1"]) if hashes.get("sha1") else None,
                sha512=str(hashes["sha512"]) if hashes.get("sha512") else None,
                file_size=int(fobj.get("fileSize", 0)),
                download_urls=[str(u) for u in (fobj.get("downloads") or [])],
                env_client=env_client,
                env_server=env_server,
            )
        )

    return MrpackInspectResult(
        name=str(index.get("name") or path.stem),
        version_id=str(index.get("versionId") or "unknown"),
        summary=str(index.get("summary") or ""),
        mc_version=mc_version,
        loader=loader,
        loader_version=loader_version,
        mod_count=len(mods),
        client_only_count=client_only,
        server_only_count=server_only,
        overrides_count=overrides_count,
        mods=mods,
    )


def _normalize_env_side(side: str | None) -> str:
    if side in ("required", "optional", "unsupported"):
        return side
    return "required"


async def export_mrpack(
    instance_path: str,
    output_path: str,
    allowed_roots: AllowedRoots,
    client: ModrinthClient,
    *,
    pack_name: str | None = None,
    pack_version: str = "1.0.0",
    include_configs: bool = True,
) -> MrpackExportResult:
    """Export a local Minecraft instance to a valid Modrinth .mrpack archive."""
    instance_dir = resolve_safe_path(instance_path, allowed_roots, must_exist=True)
    if not instance_dir.is_dir():
        raise ToolError(f"Instance path is not a directory: '{instance_dir}'.")

    out_path = resolve_safe_path(output_path, allowed_roots, must_exist=False)
    if out_path.suffix.lower() != ".mrpack":
        raise ToolError("output_path must end with '.mrpack'.")
    if out_path.is_dir():
        raise ToolError(f"output_path is an existing directory: '{out_path}'.")

    game_dir = resolve_game_dir(instance_dir)
    mods_dir = game_dir / "mods"
    config_dir = game_dir / "config"
    meta = detect_instance_metadata(instance_dir)
    warnings: list[str] = []

    active_jars = (
        sorted((p for p in mods_dir.iterdir() if p.is_file() and p.name.endswith(".jar")), key=lambda p: p.name.lower())
        if mods_dir.is_dir()
        else []
    )
    jar_info = [(jar, *_file_hashes(jar)) for jar in active_jars]
    ver_map = await client.get_versions_by_hashes([sha512 for _, _, sha512, _ in jar_info]) if jar_info else {}
    pids = [str(v["project_id"]) for v in ver_map.values() if v.get("project_id")]
    projs = await client.get_projects(pids) if pids else {}

    index_files: list[dict[str, Any]] = []
    override_jars: list[Path] = []

    for jar, sha1, sha512, size in jar_info:
        vobj = ver_map.get(sha512)
        if vobj is None:
            override_jars.append(jar)
            continue
        files = vobj.get("files") or []
        matched_file = next(
            (f for f in files if (f.get("hashes") or {}).get("sha512", "").lower() == sha512),
            files[0] if files else None,
        )
        url = str(matched_file.get("url") or "") if matched_file else ""
        if not url:
            override_jars.append(jar)
            continue
        proj = projs.get(str(vobj.get("project_id"))) or {}
        index_files.append(
            {
                "path": f"mods/{jar.name}",
                "hashes": {"sha1": sha1, "sha512": sha512},
                "env": {
                    "client": _normalize_env_side(proj.get("client_side")),
                    "server": _normalize_env_side(proj.get("server_side")),
                },
                "downloads": [url],
                "fileSize": size,
            }
        )

    deps: dict[str, str] = {}
    if meta and meta.mc_version != "unknown":
        deps["minecraft"] = meta.mc_version
    else:
        warnings.append("Could not detect Minecraft version; 'dependencies.minecraft' omitted from manifest.")
    if meta and meta.loader in _LOADER_TO_DEP_KEY and meta.loader_version != "unknown":
        deps[_LOADER_TO_DEP_KEY[meta.loader]] = meta.loader_version

    manifest = {
        "formatVersion": 1,
        "game": "minecraft",
        "versionId": pack_version,
        "name": pack_name or (meta.name if meta else instance_dir.name),
        "summary": "Exported by modrinth-diag-mcp",
        "files": index_files,
        "dependencies": deps,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".mrpack-", suffix=".tmp", dir=out_path.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    override_count = 0

    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("modrinth.index.json", json.dumps(manifest, indent=2))
            for jar in override_jars:
                zf.write(jar, arcname=f"overrides/mods/{jar.name}")
                override_count += 1
            if include_configs and config_dir.is_dir():
                base_cfg = config_dir.resolve()
                for cfg in sorted(base_cfg.rglob("*")):
                    if not cfg.is_file() or cfg.is_symlink():
                        continue
                    rel = cfg.relative_to(base_cfg).as_posix()
                    zf.write(cfg, arcname=f"overrides/config/{rel}")
                    override_count += 1
        tmp_path.replace(out_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    if override_jars:
        warnings.append(f"{len(override_jars)} local-only JAR(s) packed under overrides/mods/.")

    return MrpackExportResult(
        output_path=str(out_path),
        modrinth_mod_count=len(index_files),
        override_file_count=override_count,
        total_size_bytes=out_path.stat().st_size,
        warnings=warnings,
    )
