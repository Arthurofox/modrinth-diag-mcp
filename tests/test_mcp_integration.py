"""In-memory MCP SDK v2 Client integration tests for local (11 tools) and remote (5 tools) modes."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
from mcp.client import Client

from modrinth_diag_mcp.modrinth import ModrinthClient
from modrinth_diag_mcp.security import AllowedRoots
from modrinth_diag_mcp.server import create_server
from tests.conftest import MockModrinthState, make_fabric_jar


async def test_local_mode_registers_all_11_tools_and_executes_end_to_end(
    sandbox_roots: tuple[Path, AllowedRoots],
    mock_modrinth_state: MockModrinthState,
    mock_modrinth_client: ModrinthClient,
) -> None:
    root, roots = sandbox_roots
    inst = root / "DemoPack"
    (inst / "mods").mkdir(parents=True)
    (inst / "config").mkdir(parents=True)
    (inst / "logs").mkdir(parents=True)
    (inst / "profile.json").write_text(
        json.dumps({"name": "DemoPack", "game_version": "1.21.1", "loader": "fabric"}),
        encoding="utf-8",
    )
    (inst / "config" / "test.toml").write_text("enabled = true\n", encoding="utf-8")
    (inst / "logs" / "latest.log").write_text(
        "java.lang.OutOfMemoryError: Java heap space\n\tat java.base/java.util.Arrays.copyOf(Arrays.java:1)\n",
        encoding="utf-8",
    )
    jar_path = inst / "mods" / "sodium-0.6.0.jar"
    make_fabric_jar(jar_path, "sodium", "Sodium", "0.6.0")
    mock_modrinth_state.add_project("P_SODIUM", "sodium", "Sodium")
    mock_modrinth_state.add_version(
        version_id="V_SODIUM",
        project_id="P_SODIUM",
        version_number="0.6.0",
        game_versions=["1.21.1"],
        loaders=["fabric"],
        filename="sodium-0.6.0.jar",
        jar_bytes=jar_path.read_bytes(),
    )

    spark_fixture = (Path(__file__).parent / "fixtures" / "spark" / "sample_profile.json").read_bytes()
    spark_http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=spark_fixture))
    )

    try:
        server = create_server(
            mode="local",
            allowed_roots=roots,
            modrinth_client=mock_modrinth_client,
            spark_http_client=spark_http,
        )
        async with Client(server) as client:
            listed = await client.list_tools()
            names = {t.name for t in listed.tools}
            assert names == {
                "search_modrinth",
                "get_project_details",
                "get_project_versions",
                "check_compatibility_matrix",
                "analyze_crash_log",
                "analyze_spark_profile",
                "list_instances",
                "inspect_instance_mods",
                "list_mod_configs",
                "read_mod_config",
                "edit_mod_config",
                "modify_instance_mods",
                "migrate_instance_version",
                "inspect_mrpack",
                "export_mrpack",
                "list_snapshots",
                "rollback_snapshot",
                "bisect_crash",
            }

            prompts = await client.list_prompts()
            prompt_names = {p.name for p in prompts.prompts}
            assert prompt_names == {
                "fix_crash",
                "upgrade_modpack",
                "diagnose_lag",
                "prepare_server_pack",
            }
            got_prompt = await client.get_prompt("fix_crash", {"instance_path": str(inst)})
            assert len(got_prompt.messages) >= 1

            r_search = await client.call_tool("search_modrinth", {"query": "sodium"})
            assert not r_search.is_error
            assert r_search.structured_content["results"][0]["slug"] == "sodium"

            r_inst = await client.call_tool("list_instances", {})
            assert not r_inst.is_error
            assert r_inst.structured_content["instances"][0]["name"] == "DemoPack"

            r_crash = await client.call_tool("analyze_crash_log", {"instance_path": str(inst)})
            assert not r_crash.is_error
            assert r_crash.structured_content["crash_category"] == "oom"

            r_spark = await client.call_tool(
                "analyze_spark_profile",
                {"spark_url_or_file": "https://spark.lucko.me/Demo1"},
            )
            assert not r_spark.is_error
            assert r_spark.structured_content["tps_avg"] == 14.25

            r_cfg = await client.call_tool(
                "read_mod_config",
                {"instance_path": str(inst), "config_filename": "test.toml"},
            )
            assert not r_cfg.is_error
            assert "enabled = true" in r_cfg.structured_content["content"]

            r_trav = await client.call_tool(
                "read_mod_config",
                {"instance_path": str(inst), "config_filename": "../profile.json"},
            )
            assert r_trav.is_error
    finally:
        await spark_http.aclose()


async def test_remote_mode_exposes_only_5_stateless_tools_and_blocks_fs(
    mock_modrinth_client: ModrinthClient,
) -> None:
    server = create_server(mode="remote", modrinth_client=mock_modrinth_client)
    async with Client(server) as client:
        listed = await client.list_tools()
        names = {t.name for t in listed.tools}
        assert names == {
            "search_modrinth",
            "get_project_details",
            "get_project_versions",
            "check_compatibility_matrix",
            "analyze_crash_log",
            "analyze_spark_profile",
        }
        prompts = await client.list_prompts()
        assert len(prompts.prompts) == 4

        r_raw = await client.call_tool(
            "analyze_crash_log",
            {"raw_log_text": "java.lang.OutOfMemoryError: Java heap space"},
        )
        assert not r_raw.is_error
        assert r_raw.structured_content["crash_category"] == "oom"

        r_fs_log = await client.call_tool("analyze_crash_log", {"instance_path": "/etc/passwd"})
        assert r_fs_log.is_error

        r_fs_spark = await client.call_tool("analyze_spark_profile", {"spark_url_or_file": "C:\\secret.json"})
        assert r_fs_spark.is_error

        r_fs_compat = await client.call_tool(
            "check_compatibility_matrix",
            {"instance_path": "/etc/passwd", "target_mc_version": "1.21.4", "target_loader": "fabric"},
        )
        assert r_fs_compat.is_error

    # Verify streamable HTTP ASGI app builds cleanly.
    app = server.streamable_http_app()
    assert app is not None
