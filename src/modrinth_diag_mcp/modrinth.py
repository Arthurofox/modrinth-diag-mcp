"""Modrinth API v2 async client with SQLite TTL caching, batching, and rate-limit protection."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import Any

import anyio
import httpx
from mcp.server.mcpserver.exceptions import ToolError

from modrinth_diag_mcp.models import (
    CompatibilityMatrixResult,
    CompatibleProject,
    IncompatiblePair,
    MissingDependency,
    ProjectDetailsResult,
    ProjectVersionInfo,
    ProjectVersionsResult,
    SearchResultItem,
    SearchResults,
    VersionDependency,
)
from modrinth_diag_mcp.security import validate_modrinth_cdn_url

DEFAULT_USER_AGENT = "Arthurofox/modrinth-diag-mcp/1.0.0 (https://github.com/Arthurofox/modrinth-diag-mcp)"
_MAX_PROJECT_BODY_CHARS = 4000
MODRINTH_API_BASE = "https://api.modrinth.com/v2"
_SHA512_RE = re.compile(r"^[0-9a-fA-F]{128}$")
_BATCH_SIZE = 100
_RATE_LIMIT_MAX = 290
_RATE_LIMIT_WINDOW = 60.0
_CACHE_TTL_SHORT = 300.0
_CACHE_TTL_LONG = 3600.0


def default_cache_path() -> Path:
    """Return the default SQLite cache file path in the user's cache directory."""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return base / "modrinth-diag-mcp" / "cache.sqlite3"


class SQLiteTTLCache:
    """Small SQLite-backed JSON TTL cache with explicit connection lifecycle."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self._is_memory = db_path == ":memory:"
        if self._is_memory:
            self._conn: sqlite3.Connection | None = sqlite3.connect(":memory:")
            self._path: Path | None = None
        else:
            path = Path(db_path) if db_path is not None else default_cache_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            self._path = path
            self._conn = sqlite3.connect(path)

        with self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS http_cache (
                    cache_key TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    expires_at REAL NOT NULL
                )
                """
            )

    def get(self, key: str, *, now: float | None = None) -> Any | None:
        """Return cached JSON value if present and unexpired, else None."""
        if self._conn is None:
            return None
        current = time.time() if now is None else now
        row = self._conn.execute(
            "SELECT payload, expires_at FROM http_cache WHERE cache_key = ?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        payload_text, expires_at = row
        if expires_at <= current:
            with self._conn:
                self._conn.execute("DELETE FROM http_cache WHERE cache_key = ?", (key,))
            return None
        return json.loads(payload_text)

    def set(self, key: str, value: Any, ttl_seconds: float, *, now: float | None = None) -> None:
        """Store a JSON-serializable payload with a TTL in seconds."""
        if self._conn is None:
            return
        current = time.time() if now is None else now
        expires_at = current + ttl_seconds
        serialized = json.dumps(value, separators=(",", ":"))
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO http_cache (cache_key, payload, expires_at)
                VALUES (?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    payload = excluded.payload,
                    expires_at = excluded.expires_at
                """,
                (key, serialized, expires_at),
            )

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None


def _select_primary_file(version_obj: dict[str, Any]) -> tuple[str | None, str | None]:
    files = version_obj.get("files") or []
    if not files:
        return None, None
    primary = next((f for f in files if f.get("primary")), files[0])
    hashes = primary.get("hashes") or {}
    return primary.get("url"), hashes.get("sha512")


def _to_version_info(version_obj: dict[str, Any]) -> ProjectVersionInfo:
    deps: list[VersionDependency] = []
    for dep in version_obj.get("dependencies") or []:
        dep_type = dep.get("dependency_type", "required")
        if dep_type not in ("required", "optional", "incompatible", "embedded"):
            dep_type = "optional"
        deps.append(
            VersionDependency(
                project_id=dep.get("project_id"),
                version_id=dep.get("version_id"),
                dependency_type=dep_type,
            )
        )
    download_url, sha512 = _select_primary_file(version_obj)
    return ProjectVersionInfo(
        version_id=str(version_obj["id"]),
        version_number=str(version_obj.get("version_number", "")),
        game_versions=list(version_obj.get("game_versions") or []),
        loaders=list(version_obj.get("loaders") or []),
        dependencies=deps,
        download_url=download_url,
        sha512=sha512,
    )


class ModrinthClient:
    """Async Modrinth API v2 client honoring rate limits and SQLite TTL caching."""

    def __init__(
        self,
        *,
        user_agent: str = DEFAULT_USER_AGENT,
        cache_path: Path | str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
    ) -> None:
        self.user_agent = user_agent
        self.cache = SQLiteTTLCache(cache_path)
        self._client = httpx.AsyncClient(
            base_url=MODRINTH_API_BASE,
            headers={"User-Agent": user_agent, "Accept": "application/json"},
            timeout=timeout,
            transport=transport,
        )
        self._download_client = httpx.AsyncClient(
            headers={"User-Agent": user_agent},
            timeout=60.0,
            transport=transport,
            follow_redirects=False,
        )
        self._request_timestamps: deque[float] = deque()

    async def aclose(self) -> None:
        """Close HTTP clients and SQLite cache."""
        await self._client.aclose()
        await self._download_client.aclose()
        self.cache.close()

    async def _throttle(self) -> None:
        while True:
            now = time.monotonic()
            while self._request_timestamps and (now - self._request_timestamps[0]) >= _RATE_LIMIT_WINDOW:
                self._request_timestamps.popleft()
            if len(self._request_timestamps) < _RATE_LIMIT_MAX:
                self._request_timestamps.append(now)
                return
            wait_for = _RATE_LIMIT_WINDOW - (now - self._request_timestamps[0]) + 0.05
            await anyio.sleep(max(wait_for, 0.05))

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
    ) -> Any:
        max_attempts = 3
        for attempt in range(max_attempts):
            await self._throttle()
            try:
                resp = await self._client.request(method, path, params=params, json=json_body)
            except httpx.HTTPError as exc:
                raise ToolError(f"Modrinth API network error for {method} {path}: {exc}") from exc

            if resp.status_code == 429:
                if attempt == max_attempts - 1:
                    raise ToolError(
                        "Modrinth API rate limit exceeded (HTTP 429). Wait a moment and retry."
                    )
                retry_after = resp.headers.get("Retry-After") or resp.headers.get("X-Ratelimit-Reset")
                try:
                    delay = min(float(retry_after), 10.0) if retry_after else 1.5 * (attempt + 1)
                except ValueError:
                    delay = 1.5 * (attempt + 1)
                await anyio.sleep(max(delay, 0.1))
                continue

            if resp.status_code == 404:
                raise ToolError(f"Modrinth resource not found ({path}).")
            if resp.status_code >= 400:
                detail = resp.text[:300].strip()
                raise ToolError(f"Modrinth API error {resp.status_code} on {path}: {detail}")

            return resp.json()
        raise ToolError("Modrinth API request failed after retries.")

    async def search_modrinth(
        self,
        query: str,
        mc_version: str | None = None,
        loader: str | None = None,
        project_type: str = "mod",
        limit: int = 10,
    ) -> SearchResults:
        """Search Modrinth projects filtered by MC version, loader, and project type."""
        if not 1 <= limit <= 100:
            raise ToolError("Parameter 'limit' must be between 1 and 100.")

        facets: list[list[str]] = [[f"project_type:{project_type}"]]
        if mc_version:
            facets.append([f"versions:{mc_version}"])
        if loader:
            facets.append([f"categories:{loader}"])

        cache_key = f"search:{query}:{mc_version}:{loader}:{project_type}:{limit}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return SearchResults.model_validate(cached)

        data = await self._request(
            "GET",
            "/search",
            params={
                "query": query,
                "facets": json.dumps(facets, separators=(",", ":")),
                "limit": limit,
            },
        )
        hits = data.get("hits") or []

        # Batch resolve latest_version IDs to human-readable version numbers when available.
        latest_ids = [h["latest_version"] for h in hits if h.get("latest_version")]
        version_map: dict[str, str] = {}
        if latest_ids:
            versions_by_id = await self.get_versions_by_ids(latest_ids)
            for vid, vobj in versions_by_id.items():
                version_map[vid] = str(vobj.get("version_number", vid))

        items = [
            SearchResultItem(
                project_id=str(h["project_id"]),
                slug=str(h["slug"]),
                title=str(h.get("title", h["slug"])),
                downloads=int(h.get("downloads", 0)),
                client_side=str(h.get("client_side", "unknown")),
                server_side=str(h.get("server_side", "unknown")),
                latest_compatible_version=(
                    version_map.get(h["latest_version"], h.get("latest_version"))
                    if h.get("latest_version")
                    else None
                ),
            )
            for h in hits
        ]
        result = SearchResults(results=items)
        self.cache.set(cache_key, result.model_dump(), _CACHE_TTL_SHORT)
        return result

    async def get_project(self, id_or_slug: str) -> dict[str, Any]:
        """Fetch a single Modrinth project by ID or slug."""
        key = f"project:{id_or_slug}"
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        data = await self._request("GET", f"/project/{id_or_slug}")
        self.cache.set(key, data, _CACHE_TTL_LONG)
        if data.get("id"):
            self.cache.set(f"project:{data['id']}", data, _CACHE_TTL_LONG)
        if data.get("slug"):
            self.cache.set(f"project:{data['slug']}", data, _CACHE_TTL_LONG)
        return data

    async def get_project_details(self, id_or_slug: str) -> ProjectDetailsResult:
        """Fetch a compact structured summary card for a Modrinth project."""
        if not id_or_slug or not id_or_slug.strip():
            raise ToolError("project_id_or_slug cannot be empty.")
        data = await self.get_project(id_or_slug.strip())
        raw_body = str(data.get("body") or "")
        truncated = len(raw_body) > _MAX_PROJECT_BODY_CHARS
        body = raw_body[:_MAX_PROJECT_BODY_CHARS] + ("\n... (truncated)" if truncated else "")
        lic = data.get("license")
        license_id = str(lic.get("id") or lic.get("name")) if isinstance(lic, dict) else (str(lic) if lic else None)
        return ProjectDetailsResult(
            project_id=str(data["id"]),
            slug=str(data.get("slug") or data["id"]),
            title=str(data.get("title") or data.get("slug") or data["id"]),
            description=str(data.get("description") or ""),
            project_type=str(data.get("project_type") or "mod"),
            categories=[str(c) for c in (data.get("categories") or [])],
            downloads=int(data.get("downloads", 0)),
            followers=int(data.get("followers", 0)),
            client_side=str(data.get("client_side") or "unknown"),
            server_side=str(data.get("server_side") or "unknown"),
            license=license_id,
            source_url=data.get("source_url"),
            issues_url=data.get("issues_url"),
            wiki_url=data.get("wiki_url"),
            body=body,
            body_truncated=truncated,
        )

    async def get_projects(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        """Batch fetch Modrinth projects by IDs."""
        unique_ids = list(dict.fromkeys(i for i in ids if i))
        result: dict[str, dict[str, Any]] = {}
        missing: list[str] = []

        for pid in unique_ids:
            cached = self.cache.get(f"project:{pid}")
            if cached is not None:
                result[pid] = cached
            else:
                missing.append(pid)

        for i in range(0, len(missing), _BATCH_SIZE):
            chunk = missing[i : i + _BATCH_SIZE]
            items = await self._request(
                "GET",
                "/projects",
                params={"ids": json.dumps(chunk, separators=(",", ":"))},
            )
            for item in items:
                pid = str(item["id"])
                result[pid] = item
                self.cache.set(f"project:{pid}", item, _CACHE_TTL_LONG)
                if item.get("slug"):
                    self.cache.set(f"project:{item['slug']}", item, _CACHE_TTL_LONG)

        return result

    async def get_versions_by_ids(self, version_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Batch fetch Modrinth version objects by version ID."""
        unique_ids = list(dict.fromkeys(v for v in version_ids if v))
        result: dict[str, dict[str, Any]] = {}
        missing: list[str] = []

        for vid in unique_ids:
            cached = self.cache.get(f"version:{vid}")
            if cached is not None:
                result[vid] = cached
            else:
                missing.append(vid)

        for i in range(0, len(missing), _BATCH_SIZE):
            chunk = missing[i : i + _BATCH_SIZE]
            items = await self._request(
                "GET",
                "/versions",
                params={"ids": json.dumps(chunk, separators=(",", ":"))},
            )
            for item in items:
                vid = str(item["id"])
                result[vid] = item
                self.cache.set(f"version:{vid}", item, _CACHE_TTL_LONG)

        return result

    async def get_version(self, version_id: str) -> dict[str, Any]:
        """Fetch a single Modrinth version by ID."""
        key = f"version:{version_id}"
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        data = await self._request("GET", f"/version/{version_id}")
        self.cache.set(key, data, _CACHE_TTL_LONG)
        return data

    async def get_project_versions(
        self,
        project_id_or_slug: str,
        mc_version: str | None = None,
        loader: str | None = None,
        featured_only: bool = False,
    ) -> ProjectVersionsResult:
        """List compatible versions and dependency trees for a Modrinth project."""
        if not project_id_or_slug.strip():
            raise ToolError("project_id_or_slug cannot be empty.")

        cache_key = f"proj_versions:{project_id_or_slug}:{mc_version}:{loader}:{featured_only}"
        cached = self.cache.get(cache_key)
        if cached is not None:
            return ProjectVersionsResult.model_validate(cached)

        params: dict[str, str] = {}
        if loader:
            params["loaders"] = json.dumps([loader])
        if mc_version:
            params["game_versions"] = json.dumps([mc_version])
        if featured_only:
            params["featured"] = "true"

        raw_versions = await self._request(
            "GET",
            f"/project/{project_id_or_slug}/version",
            params=params,
        )
        project_id = (
            str(raw_versions[0]["project_id"])
            if raw_versions
            else str((await self.get_project(project_id_or_slug))["id"])
        )
        versions = [_to_version_info(v) for v in raw_versions]
        result = ProjectVersionsResult(project_id=project_id, versions=versions)
        self.cache.set(cache_key, result.model_dump(), _CACHE_TTL_SHORT)
        return result

    async def get_versions_by_hashes(
        self,
        hashes: list[str],
        algorithm: str = "sha512",
    ) -> dict[str, dict[str, Any]]:
        """Batch resolve file hashes via POST /v2/version_files with per-hash caching."""
        unique_hashes = list(dict.fromkeys(h.lower() for h in hashes if h))
        resolved: dict[str, dict[str, Any]] = {}
        missing: list[str] = []

        for h in unique_hashes:
            cached = self.cache.get(f"hash:{algorithm}:{h}")
            if cached is not None:
                if cached is not False:
                    resolved[h] = cached
            else:
                missing.append(h)

        for i in range(0, len(missing), _BATCH_SIZE):
            chunk = missing[i : i + _BATCH_SIZE]
            batch_resp = await self._request(
                "POST",
                "/version_files",
                json_body={"hashes": chunk, "algorithm": algorithm},
            )
            for h in chunk:
                vobj = batch_resp.get(h)
                if vobj is not None:
                    resolved[h] = vobj
                    self.cache.set(f"hash:{algorithm}:{h}", vobj, _CACHE_TTL_LONG)
                else:
                    # Cache negative lookup briefly to avoid hammering API on local-only JARs.
                    self.cache.set(f"hash:{algorithm}:{h}", False, _CACHE_TTL_SHORT)

        return resolved

    async def get_updates_by_hashes(
        self,
        hashes: list[str],
        loaders: list[str],
        game_versions: list[str],
        algorithm: str = "sha512",
    ) -> dict[str, dict[str, Any]]:
        """Batch fetch latest compatible versions for file hashes via POST /v2/version_files/update."""
        unique_hashes = list(dict.fromkeys(h.lower() for h in hashes if h))
        if not unique_hashes:
            return {}

        loaders_key = ",".join(sorted(loaders))
        gv_key = ",".join(sorted(game_versions))
        resolved: dict[str, dict[str, Any]] = {}
        missing: list[str] = []

        for h in unique_hashes:
            cached = self.cache.get(f"update:{algorithm}:{loaders_key}:{gv_key}:{h}")
            if cached is not None:
                if cached is not False:
                    resolved[h] = cached
            else:
                missing.append(h)

        for i in range(0, len(missing), _BATCH_SIZE):
            chunk = missing[i : i + _BATCH_SIZE]
            batch_resp = await self._request(
                "POST",
                "/version_files/update",
                json_body={
                    "hashes": chunk,
                    "algorithm": algorithm,
                    "loaders": loaders,
                    "game_versions": game_versions,
                },
            )
            for h in chunk:
                vobj = batch_resp.get(h)
                ckey = f"update:{algorithm}:{loaders_key}:{gv_key}:{h}"
                if vobj is not None:
                    resolved[h] = vobj
                    self.cache.set(ckey, vobj, _CACHE_TTL_SHORT)
                else:
                    self.cache.set(ckey, False, _CACHE_TTL_SHORT)

        return resolved

    async def download_verified_file(
        self,
        url: str,
        expected_sha512: str | None,
        dest: Path,
    ) -> None:
        """Download a JAR from cdn.modrinth.com, verify SHA-512, and atomically move into dest."""
        validate_modrinth_cdn_url(url)
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".dl-", suffix=".part", dir=dest.parent)
        os.close(fd)
        tmp_path = Path(tmp_name)
        hasher = hashlib.sha512()

        try:
            async with self._download_client.stream("GET", url) as resp:
                if resp.status_code >= 400:
                    raise ToolError(
                        f"Failed to download mod file from {url}: HTTP {resp.status_code}."
                    )
                async with await anyio.open_file(tmp_path, "wb") as fh:
                    async for chunk in resp.aiter_bytes(65536):
                        hasher.update(chunk)
                        await fh.write(chunk)

            actual_sha512 = hasher.hexdigest().lower()
            if expected_sha512 and actual_sha512 != expected_sha512.lower():
                raise ToolError(
                    f"SHA-512 verification failed for '{dest.name}': "
                    f"expected {expected_sha512}, got {actual_sha512}."
                )
            tmp_path.replace(dest)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise


async def compute_compatibility_matrix(
    client: ModrinthClient,
    projects: list[str],
    target_mc_version: str,
    target_loader: str,
) -> CompatibilityMatrixResult:
    """Check whether a set of Modrinth slugs/IDs/SHA-512 hashes can coexist cleanly."""
    if not projects:
        raise ToolError("Parameter 'projects' must contain at least one project ID, slug, or SHA-512 hash.")

    hashes = [p.lower() for p in projects if _SHA512_RE.match(p.strip())]
    hash_versions = await client.get_versions_by_hashes(hashes) if hashes else {}

    resolved_projects: list[tuple[str, dict[str, Any]]] = []
    for raw_item in projects:
        item = raw_item.strip()
        if not item:
            continue
        if _SHA512_RE.match(item):
            vobj = hash_versions.get(item.lower())
            if vobj is None:
                raise ToolError(f"SHA-512 hash '{item}' was not found on Modrinth.")
            proj = await client.get_project(str(vobj["project_id"]))
        else:
            proj = await client.get_project(item)
        resolved_projects.append((item, proj))

    all_project_ids = {str(proj["id"]) for _, proj in resolved_projects}
    id_to_label = {str(proj["id"]): str(proj.get("slug") or proj["id"]) for _, proj in resolved_projects}

    compatible: list[CompatibleProject] = []
    missing_updates: list[str] = []
    missing_dependencies: list[MissingDependency] = []
    incompat_pairs: set[tuple[str, str]] = set()
    seen_missing_deps: set[tuple[str, str]] = set()

    for raw_input, proj in resolved_projects:
        pid = str(proj["id"])
        slug = str(proj.get("slug") or pid)
        versions_res = await client.get_project_versions(
            pid,
            mc_version=target_mc_version,
            loader=target_loader,
        )
        if not versions_res.versions:
            missing_updates.append(slug)
            continue

        chosen = versions_res.versions[0]
        compatible.append(
            CompatibleProject(
                input=raw_input,
                project_id=pid,
                slug=slug,
                version_id=chosen.version_id,
                version_number=chosen.version_number,
            )
        )
        for dep in chosen.dependencies:
            if not dep.project_id:
                continue
            if dep.dependency_type == "required" and dep.project_id not in all_project_ids:
                pair = (slug, dep.project_id)
                if pair not in seen_missing_deps:
                    seen_missing_deps.add(pair)
                    missing_dependencies.append(
                        MissingDependency(required_by=slug, missing_project_id=dep.project_id)
                    )
            elif dep.dependency_type == "incompatible" and dep.project_id in all_project_ids:
                other = id_to_label[dep.project_id]
                ordered = (slug, other) if slug <= other else (other, slug)
                incompat_pairs.add(ordered)

    explicit_incompatibilities = [
        IncompatiblePair(project_a=a, project_b=b) for a, b in sorted(incompat_pairs)
    ]
    return CompatibilityMatrixResult(
        compatible=compatible,
        missing_updates=missing_updates,
        missing_dependencies=missing_dependencies,
        explicit_incompatibilities=explicit_incompatibilities,
    )
