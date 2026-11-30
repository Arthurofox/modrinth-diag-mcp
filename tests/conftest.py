"""Shared pytest fixtures, fake JAR builders, and mock Modrinth API transport."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from modrinth_diag_mcp.modrinth import ModrinthClient
from modrinth_diag_mcp.security import AllowedRoots


def make_fabric_jar(
    dest: Path,
    mod_id: str,
    name: str,
    version: str = "1.0.0",
    depends: dict[str, str] | None = None,
) -> str:
    """Create a valid Fabric mod JAR and return its SHA-512 hex digest."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "schemaVersion": 1,
        "id": mod_id,
        "version": version,
        "name": name,
        "depends": depends or {"fabricloader": ">=0.16.0"},
    }
    with zipfile.ZipFile(dest, "w") as zf:
        zf.writestr("fabric.mod.json", json.dumps(meta))
    return hashlib.sha512(dest.read_bytes()).hexdigest().lower()


def make_neoforge_jar(
    dest: Path,
    mod_id: str,
    display_name: str,
    version: str = "2.0.0",
    required_deps: list[str] | None = None,
) -> str:
    """Create a valid NeoForge mod JAR with META-INF/neoforge.mods.toml."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        'modLoader="javafml"',
        'loaderVersion="[4,)"',
        "[[mods]]",
        f'modId="{mod_id}"',
        f'version="{version}"',
        f'displayName="{display_name}"',
    ]
    for dep in required_deps or []:
        lines.extend(
            [
                f"[[dependencies.{mod_id}]]",
                f'modId="{dep}"',
                'type="required"',
                'versionRange="[1.0,)"',
            ]
        )
    with zipfile.ZipFile(dest, "w") as zf:
        zf.writestr("META-INF/neoforge.mods.toml", "\n".join(lines))
    return hashlib.sha512(dest.read_bytes()).hexdigest().lower()


class MockModrinthState:
    """In-memory mock backend for Modrinth API v2 and cdn.modrinth.com downloads."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.projects: dict[str, dict[str, Any]] = {}
        self.versions: dict[str, dict[str, Any]] = {}
        self.project_versions: dict[str, list[dict[str, Any]]] = {}
        self.hash_to_version: dict[str, dict[str, Any]] = {}
        self.hash_to_update: dict[str, dict[str, Any]] = {}
        self.cdn_files: dict[str, bytes] = {}
        self.fail_429_once_for: set[str] = set()

    def add_project(
        self,
        pid: str,
        slug: str,
        title: str,
        downloads: int = 1000,
        *,
        client_side: str = "required",
        server_side: str = "optional",
        description: str = "A Modrinth project",
        body: str = "Project body",
        wiki_url: str | None = None,
    ) -> None:
        obj = {
            "id": pid,
            "slug": slug,
            "title": title,
            "description": description,
            "project_type": "mod",
            "categories": ["optimization"],
            "downloads": downloads,
            "followers": 42,
            "client_side": client_side,
            "server_side": server_side,
            "license": {"id": "MIT"},
            "wiki_url": wiki_url,
            "body": body,
        }
        self.projects[pid] = obj
        self.projects[slug] = obj

    def add_version(
        self,
        *,
        version_id: str,
        project_id: str,
        version_number: str,
        game_versions: list[str],
        loaders: list[str],
        filename: str,
        jar_bytes: bytes,
        dependencies: list[dict[str, Any]] | None = None,
        featured: bool = True,
        sha512_override: str | None = None,
        register_hash: bool = True,
    ) -> str:
        real_sha = hashlib.sha512(jar_bytes).hexdigest().lower()
        advertised_sha = sha512_override or real_sha
        cdn_url = f"https://cdn.modrinth.com/data/{project_id}/versions/{version_id}/{filename}"
        self.cdn_files[cdn_url] = jar_bytes
        vobj = {
            "id": version_id,
            "project_id": project_id,
            "version_number": version_number,
            "game_versions": game_versions,
            "loaders": loaders,
            "featured": featured,
            "dependencies": dependencies or [],
            "files": [
                {
                    "url": cdn_url,
                    "filename": filename,
                    "primary": True,
                    "hashes": {"sha512": advertised_sha},
                }
            ],
        }
        self.versions[version_id] = vobj
        self.project_versions.setdefault(project_id, []).append(vobj)
        if register_hash:
            self.hash_to_version[real_sha] = vobj
        return real_sha

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            url_str = str(request.url)

            if request.url.host == "cdn.modrinth.com":
                if url_str in self.cdn_files:
                    return httpx.Response(200, content=self.cdn_files[url_str])
                return httpx.Response(404, text="Not found")

            path = request.url.path.removeprefix("/v2")
            if path in self.fail_429_once_for:
                self.fail_429_once_for.remove(path)
                return httpx.Response(429, headers={"Retry-After": "0.05"}, text="rate limited")

            if path == "/search":
                q = (request.url.params.get("query") or "").lower()
                facets = json.loads(request.url.params.get("facets") or "[]")
                req_mc = next((f[0].split(":", 1)[1] for f in facets if f and f[0].startswith("versions:")), None)
                req_loader = next((f[0].split(":", 1)[1] for f in facets if f and f[0].startswith("categories:")), None)
                hits = []
                seen_pids: set[str] = set()
                for proj in self.projects.values():
                    pid = proj["id"]
                    if pid in seen_pids:
                        continue
                    seen_pids.add(pid)
                    if q and q not in proj["title"].lower() and q not in proj["slug"].lower():
                        continue
                    pvers = self.project_versions.get(pid, [])
                    compat = [
                        v
                        for v in pvers
                        if (not req_mc or req_mc in v["game_versions"])
                        and (not req_loader or req_loader in v["loaders"])
                    ]
                    if (req_mc or req_loader) and not compat:
                        continue
                    hits.append(
                        {
                            "project_id": pid,
                            "slug": proj["slug"],
                            "title": proj["title"],
                            "downloads": proj["downloads"],
                            "client_side": proj["client_side"],
                            "server_side": proj["server_side"],
                            "latest_version": compat[0]["id"] if compat else None,
                        }
                    )
                limit = int(request.url.params.get("limit") or 10)
                return httpx.Response(200, json={"hits": hits[:limit]})

            if path == "/projects":
                ids = json.loads(request.url.params.get("ids") or "[]")
                return httpx.Response(200, json=[self.projects[i] for i in ids if i in self.projects])

            if path == "/versions":
                ids = json.loads(request.url.params.get("ids") or "[]")
                return httpx.Response(200, json=[self.versions[i] for i in ids if i in self.versions])

            if path.startswith("/project/") and path.endswith("/version"):
                key = path.removeprefix("/project/").removesuffix("/version")
                proj = self.projects.get(key)
                if not proj:
                    return httpx.Response(404, text="Project not found")
                pvers = list(self.project_versions.get(proj["id"], []))
                loaders = json.loads(request.url.params.get("loaders") or "[]")
                gvs = json.loads(request.url.params.get("game_versions") or "[]")
                featured = request.url.params.get("featured") == "true"
                filtered = [
                    v
                    for v in pvers
                    if (not loaders or any(ld in v["loaders"] for ld in loaders))
                    and (not gvs or any(gv in v["game_versions"] for gv in gvs))
                    and (not featured or v.get("featured"))
                ]
                return httpx.Response(200, json=filtered)

            if path.startswith("/project/"):
                key = path.removeprefix("/project/")
                proj = self.projects.get(key)
                if not proj:
                    return httpx.Response(404, text="Project not found")
                return httpx.Response(200, json=proj)

            if path.startswith("/version/"):
                vid = path.removeprefix("/version/")
                vobj = self.versions.get(vid)
                if not vobj:
                    return httpx.Response(404, text="Version not found")
                return httpx.Response(200, json=vobj)

            if path == "/version_files" and request.method == "POST":
                body = json.loads(request.content)
                out = {
                    h: self.hash_to_version[h]
                    for h in body.get("hashes", [])
                    if h in self.hash_to_version
                }
                return httpx.Response(200, json=out)

            if path == "/version_files/update" and request.method == "POST":
                body = json.loads(request.content)
                out = {
                    h: self.hash_to_update[h]
                    for h in body.get("hashes", [])
                    if h in self.hash_to_update
                }
                return httpx.Response(200, json=out)

            return httpx.Response(404, text=f"Unhandled mock route: {path}")

        return httpx.MockTransport(handler)


@pytest.fixture
def mock_modrinth_state() -> MockModrinthState:
    return MockModrinthState()


@pytest.fixture
async def mock_modrinth_client(mock_modrinth_state: MockModrinthState) -> ModrinthClient:
    client = ModrinthClient(
        user_agent="test-suite/modrinth-diag-mcp/0.1.0 (test@example.com)",
        cache_path=":memory:",
        transport=mock_modrinth_state.transport(),
    )
    yield client
    await client.aclose()


@pytest.fixture
def sandbox_roots(tmp_path: Path) -> tuple[Path, AllowedRoots]:
    root = tmp_path / "instances_root"
    root.mkdir()
    return root, AllowedRoots([root])
