"""Tests for ModrinthClient caching, batching, rate-limit retries, and compatibility matrix."""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from modrinth_diag_mcp.modrinth import ModrinthClient, compute_compatibility_matrix
from tests.conftest import MockModrinthState


async def test_user_agent_cache_and_429_retry(
    mock_modrinth_state: MockModrinthState,
    mock_modrinth_client: ModrinthClient,
) -> None:
    mock_modrinth_state.add_project("P_SODIUM", "sodium", "Sodium", downloads=5000000)
    mock_modrinth_state.add_version(
        version_id="V_SODIUM_1",
        project_id="P_SODIUM",
        version_number="0.6.0",
        game_versions=["1.21.1"],
        loaders=["fabric"],
        filename="sodium-0.6.0.jar",
        jar_bytes=b"sodium-jar",
    )
    mock_modrinth_state.fail_429_once_for.add("/search")

    res1 = await mock_modrinth_client.search_modrinth("sodium", mc_version="1.21.1", loader="fabric")
    assert len(res1.results) == 1
    assert res1.results[0].latest_compatible_version == "0.6.0"
    assert mock_modrinth_state.requests[0].headers["user-agent"] == (
        "test-suite/modrinth-diag-mcp/0.1.0 (test@example.com)"
    )

    # Second identical call hits SQLite TTL cache (no new HTTP requests).
    req_count_before = len(mock_modrinth_state.requests)
    res2 = await mock_modrinth_client.search_modrinth("sodium", mc_version="1.21.1", loader="fabric")
    assert res2 == res1
    assert len(mock_modrinth_state.requests) == req_count_before


async def test_batch_hash_lookup_chunking_and_cache(
    mock_modrinth_state: MockModrinthState,
    mock_modrinth_client: ModrinthClient,
) -> None:
    mock_modrinth_state.add_project("P1", "mod1", "Mod 1")
    hashes: list[str] = []
    for i in range(105):
        h = mock_modrinth_state.add_version(
            version_id=f"V_{i}",
            project_id="P1",
            version_number=f"1.0.{i}",
            game_versions=["1.21.1"],
            loaders=["fabric"],
            filename=f"mod-{i}.jar",
            jar_bytes=f"jar-bytes-{i}".encode(),
        )
        hashes.append(h)

    resolved = await mock_modrinth_client.get_versions_by_hashes(hashes)
    assert len(resolved) == 105
    # 105 hashes split across 2 POST /version_files calls (100 + 5).
    post_calls = [r for r in mock_modrinth_state.requests if r.url.path.endswith("/version_files")]
    assert len(post_calls) == 2

    # Second call served completely from SQLite cache.
    await mock_modrinth_client.get_versions_by_hashes(hashes)
    post_calls_after = [r for r in mock_modrinth_state.requests if r.url.path.endswith("/version_files")]
    assert len(post_calls_after) == 2


async def test_compatibility_matrix_detects_missing_deps_updates_and_incompatibilities(
    mock_modrinth_state: MockModrinthState,
    mock_modrinth_client: ModrinthClient,
) -> None:
    mock_modrinth_state.add_project("P_SODIUM", "sodium", "Sodium")
    mock_modrinth_state.add_project("P_IRIS", "iris", "Iris")
    mock_modrinth_state.add_project("P_OLD", "old-mod", "Old Mod")

    sodium_sha = mock_modrinth_state.add_version(
        version_id="V_SODIUM",
        project_id="P_SODIUM",
        version_number="0.6.0",
        game_versions=["1.21.1"],
        loaders=["fabric"],
        filename="sodium.jar",
        jar_bytes=b"sodium",
        dependencies=[
            {"project_id": "P_FABRIC_API", "dependency_type": "required"},
            {"project_id": "P_IRIS", "dependency_type": "incompatible"},
        ],
    )
    mock_modrinth_state.add_version(
        version_id="V_IRIS",
        project_id="P_IRIS",
        version_number="1.8.0",
        game_versions=["1.21.1"],
        loaders=["fabric"],
        filename="iris.jar",
        jar_bytes=b"iris",
    )
    mock_modrinth_state.add_version(
        version_id="V_OLD",
        project_id="P_OLD",
        version_number="1.0.0",
        game_versions=["1.20.1"],
        loaders=["fabric"],
        filename="old.jar",
        jar_bytes=b"old",
    )

    matrix = await compute_compatibility_matrix(
        mock_modrinth_client,
        projects=[sodium_sha, "iris", "old-mod"],
        target_mc_version="1.21.1",
        target_loader="fabric",
    )

    assert [c.slug for c in matrix.compatible] == ["sodium", "iris"]
    assert matrix.missing_updates == ["old-mod"]
    assert len(matrix.missing_dependencies) == 1
    assert matrix.missing_dependencies[0].required_by == "sodium"
    assert matrix.missing_dependencies[0].missing_project_id == "P_FABRIC_API"
    assert len(matrix.explicit_incompatibilities) == 1
    assert (matrix.explicit_incompatibilities[0].project_a, matrix.explicit_incompatibilities[0].project_b) == (
        "iris",
        "sodium",
    )


async def test_download_verified_file_rejects_bad_sha512(
    tmp_path: Path,
    mock_modrinth_state: MockModrinthState,
    mock_modrinth_client: ModrinthClient,
) -> None:
    mock_modrinth_state.add_project("P1", "demo", "Demo")
    mock_modrinth_state.add_version(
        version_id="V1",
        project_id="P1",
        version_number="1.0.0",
        game_versions=["1.21.1"],
        loaders=["fabric"],
        filename="demo.jar",
        jar_bytes=b"tampered-payload",
        sha512_override="0" * 128,
    )
    dest = tmp_path / "demo.jar"
    with pytest.raises(ToolError, match="SHA-512 verification failed"):
        await mock_modrinth_client.download_verified_file(
            "https://cdn.modrinth.com/data/P1/versions/V1/demo.jar",
            "0" * 128,
            dest,
        )
    assert not dest.exists()


async def test_get_project_details_truncates_large_body(
    mock_modrinth_state: MockModrinthState,
    mock_modrinth_client: ModrinthClient,
) -> None:
    mock_modrinth_state.add_project(
        "P_BIG",
        "bigmod",
        "Big Mod",
        description="A big optimization mod",
        body="A" * 5000,
        wiki_url="https://wiki.example.com/bigmod",
    )
    details = await mock_modrinth_client.get_project_details("bigmod")
    assert details.project_id == "P_BIG"
    assert details.license == "MIT"
    assert details.wiki_url == "https://wiki.example.com/bigmod"
    assert details.body_truncated is True
    assert len(details.body) < 4100
