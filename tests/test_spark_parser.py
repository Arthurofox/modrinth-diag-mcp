"""Tests for Spark profiler JSON parser and URL/local-file security handling."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from modrinth_diag_mcp.security import AllowedRoots
from modrinth_diag_mcp.spark_parser import analyze_spark_source, parse_spark_json

SPARK_FIXTURE = Path(__file__).parent / "fixtures" / "spark" / "sample_profile.json"


def test_parse_spark_json_fixture() -> None:
    data = json.loads(SPARK_FIXTURE.read_text(encoding="utf-8"))
    res = parse_spark_json(data)
    assert res.tps_avg == 14.25
    assert res.mspt_p95 == 78.4
    assert len(res.top_tick_consumers) == 3
    top = res.top_tick_consumers[0]
    assert top.mod_id == "create"
    assert top.method == "KineticBlockEntity.tick"
    assert top.percent_tick == 62.0


def test_parse_spark_json_children_refs_and_times_format() -> None:
    """Verify Spark v2 flat childrenRefs pool with time=0 and non-empty times[]."""
    data = {
        "metadata": {
            "platformStatistics": {
                "tps": {"last1m": 19.31},
                "mspt": {"last1m": {"percentile95": 2.29}},
            }
        },
        "classSources": {
            "com.seibel.distanthorizons.core.render.LodRenderer": "distanthorizons",
        },
        "threads": [
            {
                "name": "Render thread",
                "time": 0,
                "times": [1000.0],
                "childrenRefs": [2],
                "children": [
                    {
                        "className": "com.seibel.distanthorizons.core.render.LodRenderer",
                        "methodName": "render",
                        "time": 0,
                        "times": [700.0],
                        "childrenRefs": [],
                        "children": [],
                    },
                    {
                        "className": "net.minecraft.client.Minecraft",
                        "methodName": "runTick",
                        "time": 0,
                        "times": [300.0],
                        "childrenRefs": [],
                        "children": [],
                    },
                    {
                        "className": "java.lang.Thread",
                        "methodName": "run",
                        "time": 0,
                        "times": [1000.0],
                        "childrenRefs": [0, 1],
                        "children": [],
                    },
                ],
            }
        ],
    }
    res = parse_spark_json(data)
    assert res.tps_avg == 19.31
    assert res.mspt_p95 == 2.29
    assert len(res.top_tick_consumers) == 2
    assert res.top_tick_consumers[0].mod_id == "distanthorizons"
    assert res.top_tick_consumers[0].method == "LodRenderer.render"
    assert res.top_tick_consumers[0].percent_tick == 70.0
    assert len(res.top_mods) == 1
    assert res.top_mods[0].mod_id == "distanthorizons"
    assert res.top_mods[0].percent_tick == 70.0


async def test_analyze_spark_source_remote_url_and_mode_guards(tmp_path: Path) -> None:
    payload = SPARK_FIXTURE.read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://spark.lucko.me/Test1234?raw=1&full=true"
        return httpx.Response(200, content=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        res = await analyze_spark_source(
            "https://spark.lucko.me/Test1234",
            mode="remote",
            allowed_roots=None,
            http_client=http_client,
        )
        assert res.tps_avg == 14.25
        assert res.top_tick_consumers[0].mod_id == "create"

        local_file = tmp_path / "profile.json"
        local_file.write_bytes(payload)

        with pytest.raises(ToolError, match="disabled in remote mode"):
            await analyze_spark_source(
                str(local_file),
                mode="remote",
                allowed_roots=None,
                http_client=http_client,
            )

        local_res = await analyze_spark_source(
            str(local_file),
            mode="local",
            allowed_roots=AllowedRoots([tmp_path]),
            http_client=http_client,
        )
        assert local_res.mspt_p95 == 78.4

        with pytest.raises(ToolError, match="only https://spark.lucko.me"):
            await analyze_spark_source(
                "https://127.0.0.1/spark",
                mode="remote",
                allowed_roots=None,
                http_client=http_client,
            )
