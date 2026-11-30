"""Live end-to-end tests against api.modrinth.com, cdn.modrinth.com, and real stdio/HTTP servers.

Run explicitly with: uv run pytest -m live -v
"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import time
from pathlib import Path

import anyio
import httpx
import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from modrinth_diag_mcp.mod_inspector import inspect_instance_mods
from modrinth_diag_mcp.models import ModAction
from modrinth_diag_mcp.modrinth import ModrinthClient, compute_compatibility_matrix
from modrinth_diag_mcp.mrpack import export_mrpack, inspect_mrpack
from modrinth_diag_mcp.mutations import modify_instance_mods
from modrinth_diag_mcp.security import AllowedRoots
from modrinth_diag_mcp.snapshots import restore_snapshot
from modrinth_diag_mcp.spark_parser import analyze_spark_source

pytestmark = pytest.mark.live


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def test_live_modrinth_api_search_versions_and_matrix() -> None:
    client = ModrinthClient(cache_path=":memory:")
    try:
        search_res = await client.search_modrinth(
            "sodium", mc_version="1.21.1", loader="fabric", limit=5
        )
        assert any(hit.slug == "sodium" for hit in search_res.results)

        details = await client.get_project_details("sodium")
        assert details.slug == "sodium"
        assert details.downloads > 0
        assert details.description

        versions_res = await client.get_project_versions(
            "sodium", mc_version="1.21.1", loader="fabric"
        )
        assert len(versions_res.versions) >= 1
        assert versions_res.versions[0].download_url is not None
        assert versions_res.versions[0].sha512 is not None

        matrix = await compute_compatibility_matrix(
            client,
            projects=["sodium", "lithium", "iris"],
            target_mc_version="1.21.1",
            target_loader="fabric",
        )
        assert {c.slug for c in matrix.compatible} == {"sodium", "lithium", "iris"}
        assert matrix.missing_updates == []
    finally:
        await client.aclose()


async def test_live_install_inspect_and_rollback_in_sandbox(tmp_path: Path) -> None:
    inst = tmp_path / "LivePack"
    (inst / "mods").mkdir(parents=True)
    (inst / "config").mkdir(parents=True)
    (inst / "profile.json").write_text(
        json.dumps({"name": "LivePack", "game_version": "1.21.1", "loader": "fabric"}),
        encoding="utf-8",
    )
    roots = AllowedRoots([tmp_path])
    client = ModrinthClient(cache_path=":memory:")

    try:
        # Dry run first.
        dry = await modify_instance_mods(
            str(inst),
            [ModAction(op="install", target="ferrite-core")],
            dry_run=True,
            allowed_roots=roots,
            client=client,
        )
        assert dry.dry_run is True
        assert list((inst / "mods").glob("*.jar")) == []

        # Live download from cdn.modrinth.com with SHA-512 verification.
        applied = await modify_instance_mods(
            str(inst),
            [ModAction(op="install", target="ferrite-core")],
            dry_run=False,
            allowed_roots=roots,
            client=client,
        )
        assert applied.dry_run is False
        jars = list((inst / "mods").glob("*.jar"))
        assert len(jars) == 1

        # Live batch hash resolution + update check.
        inspected = await inspect_instance_mods(
            str(inst), check_updates=True, allowed_roots=roots, client=client
        )
        assert len(inspected.identified_mods) == 1
        assert inspected.identified_mods[0].slug == "ferrite-core"

        # Live .mrpack export + inspect round-trip before rollback.
        mrpack_out = tmp_path / "live-pack.mrpack"
        exported = await export_mrpack(str(inst), str(mrpack_out), roots, client)
        assert exported.modrinth_mod_count == 1
        inspected_pack = inspect_mrpack(str(mrpack_out), roots)
        assert inspected_pack.mod_count == 1
        assert inspected_pack.mc_version == "1.21.1"

        # Rollback removes the installed JAR.
        rb = restore_snapshot(inst, applied.snapshot_id)
        assert rb.restored is True
        assert rb.files_reverted >= 1
        assert list((inst / "mods").glob("*.jar")) == []
    finally:
        await client.aclose()


async def test_live_remote_streamable_http_server() -> None:
    port = _free_tcp_port()
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "modrinth_diag_mcp.cli",
        "--mode",
        "remote",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--cache-db",
        ":memory:",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    url = f"http://127.0.0.1:{port}/mcp"

    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if proc.returncode is not None:
                stderr = (await proc.stderr.read()).decode(errors="replace") if proc.stderr else ""
                pytest.fail(f"Remote server exited prematurely ({proc.returncode}): {stderr}")
            try:
                _reader, writer = await asyncio.wait_for(
                    asyncio.open_connection("127.0.0.1", port),
                    timeout=0.5,
                )
                writer.close()
                await writer.wait_closed()
                break
            except OSError:
                await anyio.sleep(0.2)
        else:
            pytest.fail("Timed out waiting for remote streamable-http server to listen")

        async with Client(url) as client:
            tools = await client.list_tools()
            names = {t.name for t in tools.tools}
            assert names == {
                "search_modrinth",
                "get_project_details",
                "get_project_versions",
                "check_compatibility_matrix",
                "analyze_crash_log",
                "analyze_spark_profile",
            }
            res = await client.call_tool(
                "search_modrinth",
                {"query": "lithium", "mc_version": "1.21.1", "loader": "fabric", "limit": 3},
            )
            assert not res.is_error
            assert any(r["slug"] == "lithium" for r in res.structured_content["results"])
    finally:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except TimeoutError:
            proc.kill()


async def test_live_local_stdio_subprocess(tmp_path: Path) -> None:
    inst = tmp_path / "StdioPack"
    (inst / "mods").mkdir(parents=True)
    (inst / "profile.json").write_text(
        json.dumps({"name": "StdioPack", "game_version": "1.21.1", "loader": "fabric"}),
        encoding="utf-8",
    )

    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "modrinth_diag_mcp.cli",
            "--mode",
            "local",
            "--allowed-roots",
            str(tmp_path),
            "--cache-db",
            ":memory:",
        ],
    )
    async with Client(params) as client:
        tools = await client.list_tools()
        assert len(tools.tools) == 18
        prompts = await client.list_prompts()
        assert len(prompts.prompts) == 4

        listed = await client.call_tool("list_instances", {})
        assert not listed.is_error
        assert listed.structured_content["instances"][0]["name"] == "StdioPack"

        searched = await client.call_tool(
            "search_modrinth",
            {"query": "sodium", "mc_version": "1.21.1", "loader": "fabric", "limit": 2},
        )
        assert not searched.is_error
        assert any(r["slug"] == "sodium" for r in searched.structured_content["results"])


async def test_live_spark_profile_url() -> None:
    async with httpx.AsyncClient(
        headers={"User-Agent": "modrinth-diag-mcp/0.1.0", "Accept": "application/json"},
        timeout=20.0,
    ) as http_client:
        res = await analyze_spark_source(
            "https://spark.lucko.me/j4sFYLToFH",
            mode="remote",
            allowed_roots=None,
            http_client=http_client,
        )
        assert res.tps_avg > 0
        assert res.mspt_p95 > 0
        assert len(res.top_tick_consumers) > 0
        assert len(res.top_mods) > 0
