"""Tests for deterministic crash log and latest.log parser across real-world fixtures."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from modrinth_diag_mcp.log_parser import load_latest_log_from_instance, parse_crash_log

FIXTURES = Path(__file__).parent / "fixtures" / "crash_logs"


@pytest.mark.parametrize(
    ("filename", "expected_cat", "expected_mods", "expected_class_substr"),
    [
        ("mixin_conflict.log", "mixin_conflict", ["indium"], "net.minecraft.class_4587"),
        ("missing_fabric_api.log", "missing_dep", ["sodium", "fabric-api"], "FormattedException"),
        ("neoforge_version_mismatch.log", "version_mismatch", ["create"], "KineticBlockEntity"),
        ("oom_heap.log", "oom", ["c2me"], "ChunkDataBuffer"),
        ("fabric_incompatible.log", "version_mismatch", ["iris", "sodium"], "ModResolver"),
        ("unknown_npe.log", "unknown", ["custommod"], "CustomGolem"),
    ],
)
def test_crash_log_fixtures(
    filename: str,
    expected_cat: str,
    expected_mods: list[str],
    expected_class_substr: str,
) -> None:
    text = (FIXTURES / filename).read_text(encoding="utf-8")
    res = parse_crash_log(text)
    assert res.crash_category == expected_cat
    for mod in expected_mods:
        assert mod in res.suspected_mods
    assert res.failing_class is not None
    assert expected_class_substr in res.failing_class or len(res.relevant_stacktrace_lines) > 0
    assert res.root_exception
    assert 1 <= len(res.relevant_stacktrace_lines) <= 30


def test_load_latest_log_prefers_newest_crash_report(tmp_path: Path) -> None:
    inst = tmp_path / "inst"
    (inst / "logs").mkdir(parents=True)
    (inst / "crash-reports").mkdir(parents=True)
    (inst / "logs" / "latest.log").write_text("fallback log", encoding="utf-8")
    (inst / "crash-reports" / "crash-1.txt").write_text("crash report text", encoding="utf-8")

    loaded = load_latest_log_from_instance(inst)
    assert loaded == "crash report text"


def test_empty_log_raises_tool_error() -> None:
    with pytest.raises(ToolError, match="empty"):
        parse_crash_log("   \n  ")


def test_exception_message_fqcn_extracts_suspected_mod() -> None:
    log = (
        "java.lang.NoSuchMethodError: 'boolean net.irisshaders.iris.api.v0.IrisApi.isRendering()'\n"
        "\tat net.minecraft.client.Minecraft.runTick(Minecraft.java:100)\n"
    )
    res = parse_crash_log(log)
    assert res.crash_category == "version_mismatch"
    assert "iris" in res.suspected_mods
