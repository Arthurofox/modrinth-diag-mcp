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
