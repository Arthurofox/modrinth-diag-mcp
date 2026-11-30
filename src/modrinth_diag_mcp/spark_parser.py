"""Spark profiler JSON parser and safe remote/local loader."""

from __future__ import annotations

import json
from typing import Any, Literal

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from modrinth_diag_mcp.models import SparkAnalysisResult, TickConsumer
from modrinth_diag_mcp.security import AllowedRoots, resolve_safe_path, validate_spark_url

_MAX_SPARK_BYTES = 25 * 1024 * 1024

_KNOWN_PREFIXES: tuple[tuple[str, str], ...] = (
    ("net.minecraft.", "minecraft"),
    ("com.mojang.", "minecraft"),
    ("net.fabricmc.", "fabric"),
    ("net.neoforged.", "neoforge"),
    ("net.minecraftforge.", "forge"),
    ("com.simibubi.create.", "create"),
    ("me.jellysquid.mods.sodium.", "sodium"),
    ("net.caffeinemc.mods.sodium.", "sodium"),
    ("com.ishland.c2me.", "c2me"),
    ("ca.spottedleaf.moonrise.", "moonrise"),
    ("net.coderbot.iris.", "iris"),
    ("net.irisshaders.iris.", "iris"),
    ("com.refinedmods.", "refinedstorage"),
    ("appeng.", "ae2"),
)


def _extract_tps(stats: dict[str, Any]) -> float:
    tps_obj = stats.get("tps")
    if isinstance(tps_obj, (int, float)):
        return round(float(tps_obj), 2)
    if isinstance(tps_obj, dict):
        for key in ("last1m", "last5m", "last15m", "avg"):
            val = tps_obj.get(key)
            if isinstance(val, (int, float)):
                return round(float(val), 2)
    return 0.0


def _extract_mspt_p95(stats: dict[str, Any]) -> float:
    mspt_obj = stats.get("mspt")
    if isinstance(mspt_obj, (int, float)):
        return round(float(mspt_obj), 2)
    if isinstance(mspt_obj, dict):
        for window in ("last1m", "last5m", "last15m"):
            sub = mspt_obj.get(window)
            if isinstance(sub, dict):
                val = sub.get("percentile95")
                if isinstance(val, (int, float)):
                    return round(float(val), 2)
        val = mspt_obj.get("percentile95")
        if isinstance(val, (int, float)):
            return round(float(val), 2)
    return 0.0


def _infer_mod_id(class_name: str, class_sources: dict[str, str]) -> str:
    if class_sources.get(class_name):
        return str(class_sources[class_name])
    for prefix, mod_id in _KNOWN_PREFIXES:
        if class_name.startswith(prefix):
            return mod_id
    parts = class_name.split(".")
    if len(parts) >= 3 and parts[0] in ("com", "net", "org", "me", "dev", "io", "de"):
        return parts[2].lower() if len(parts) >= 4 else parts[1].lower()
    return parts[0].lower() if parts else "unknown"


def _node_time(node: dict[str, Any]) -> float:
    times = node.get("times")
    if isinstance(times, list) and times:
        return float(sum(t for t in times if isinstance(t, (int, float))))
    val = node.get("time")
    if isinstance(val, (int, float)):
        return float(val)
    return 0.0


def _collect_self_times(
    thread: dict[str, Any],
    totals: dict[tuple[str, str], float],
    class_sources: dict[str, str],
) -> None:
    """Walk either Spark's flat childrenRefs pool or nested children tree iteratively."""
    pool = thread.get("children") or []
    root_refs = thread.get("childrenRefs") or []

    if root_refs and isinstance(pool, list):
        stack: list[int] = [int(r) for r in root_refs if isinstance(r, int) and 0 <= r < len(pool)]
        visited: set[int] = set()
        while stack:
            idx = stack.pop()
            if idx in visited:
                continue
            visited.add(idx)
            node = pool[idx]
            child_refs = [
                int(r)
                for r in (node.get("childrenRefs") or [])
                if isinstance(r, int) and 0 <= r < len(pool)
            ]
            total_t = _node_time(node)
            children_t = sum(_node_time(pool[r]) for r in child_refs)
            self_t = max(0.0, total_t - children_t)

            cls = str(node.get("className") or "")
            method = str(node.get("methodName") or "")
            if cls and method and self_t > 0:
                mod_id = _infer_mod_id(cls, class_sources)
                simple_cls = cls.rsplit(".", 1)[-1]
                key = (mod_id, f"{simple_cls}.{method}")
                totals[key] = totals.get(key, 0.0) + self_t

            stack.extend(child_refs)
        return

    # Fallback for nested children JSON format.
    node_stack: list[dict[str, Any]] = [thread]
    while node_stack:
        node = node_stack.pop()
        children = node.get("children") or []
        total_t = _node_time(node)
        children_t = sum(_node_time(c) for c in children)
        self_t = max(0.0, total_t - children_t)

        cls = str(node.get("className") or "")
        method = str(node.get("methodName") or "")
        if cls and method and self_t > 0:
            mod_id = _infer_mod_id(cls, class_sources)
            simple_cls = cls.rsplit(".", 1)[-1]
            key = (mod_id, f"{simple_cls}.{method}")
            totals[key] = totals.get(key, 0.0) + self_t

        node_stack.extend(c for c in children if isinstance(c, dict))


def parse_spark_json(data: dict[str, Any]) -> SparkAnalysisResult:
    """Parse a Spark sampler JSON object into TPS, MSPT p95, and top tick consumers."""
    if not isinstance(data, dict):
        raise ToolError("Spark profile payload must be a JSON object.")

    metadata = data.get("metadata") or {}
    stats = metadata.get("platformStatistics") or data.get("platformStatistics") or {}
    tps_avg = _extract_tps(stats)
    mspt_p95 = _extract_mspt_p95(stats)

    raw_sources = data.get("classSources") or metadata.get("classSources") or {}
    class_sources = {str(k): str(v) for k, v in raw_sources.items()} if isinstance(raw_sources, dict) else {}

    threads = data.get("threads") or []
    if not isinstance(threads, list) or not threads:
        raise ToolError("Spark JSON contains no 'threads' sampler data.")

    def _thread_score(th: dict[str, Any]) -> tuple[int, float]:
        name = str(th.get("name") or "")
        priority = 2 if name == "Server thread" else (1 if "Render" in name else 0)
        return (priority, _node_time(th))

    target_thread = max(threads, key=_thread_score)
    root_time = _node_time(target_thread)
    if root_time <= 0:
        root_time = sum(_node_time(c) for c in (target_thread.get("children") or []))

    self_totals: dict[tuple[str, str], float] = {}
    _collect_self_times(target_thread, self_totals, class_sources)

    consumers: list[TickConsumer] = []
    if root_time > 0:
        sorted_items = sorted(self_totals.items(), key=lambda kv: kv[1], reverse=True)
        for (mod_id, method), self_t in sorted_items[:15]:
            pct = round((self_t / root_time) * 100.0, 2)
            if pct <= 0:
                continue
            consumers.append(TickConsumer(mod_id=mod_id, method=method, percent_tick=pct))

    return SparkAnalysisResult(
        tps_avg=tps_avg,
        mspt_p95=mspt_p95,
        top_tick_consumers=consumers,
    )


async def analyze_spark_source(
    spark_url_or_file: str,
    *,
    mode: Literal["local", "remote"],
    allowed_roots: AllowedRoots | None,
    http_client: httpx.AsyncClient,
) -> SparkAnalysisResult:
    """Load and parse a Spark profile from a spark.lucko.me URL or a local JSON file."""
    target = spark_url_or_file.strip()
    if not target:
        raise ToolError("Parameter 'spark_url_or_file' cannot be empty.")

    if target.startswith(("http://", "https://")):
        profile_id = validate_spark_url(target)
        raw_url = f"https://spark.lucko.me/{profile_id}?raw=1&full=true"
        try:
            resp = await http_client.get(raw_url)
        except httpx.HTTPError as exc:
            raise ToolError(f"Failed to fetch Spark profile '{raw_url}': {exc}") from exc
        if resp.status_code >= 400:
            raise ToolError(f"Spark endpoint returned HTTP {resp.status_code} for '{profile_id}'.")
        if len(resp.content) > _MAX_SPARK_BYTES:
            raise ToolError("Spark profile exceeds 25 MB safety limit.")
        try:
            data = resp.json()
        except ValueError as exc:
            raise ToolError(
                "Spark endpoint did not return JSON data; export JSON (e.g. via spark2json) or use ?raw=1."
            ) from exc
        return parse_spark_json(data)

    if mode == "remote":
        raise ToolError(
            "Local Spark file paths are disabled in remote mode; provide an https://spark.lucko.me/<id> URL."
        )
    if allowed_roots is None:
        raise ToolError("AllowedRoots must be configured in local mode.")

    local_path = resolve_safe_path(target, allowed_roots, must_exist=True)
    if not local_path.is_file():
        raise ToolError(f"Spark file is not a regular file: '{local_path}'.")
    if local_path.stat().st_size > _MAX_SPARK_BYTES:
        raise ToolError("Spark JSON file exceeds 25 MB safety limit.")
    try:
        data = json.loads(local_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ToolError(f"Failed to parse Spark JSON file '{local_path}': {exc}") from exc
    return parse_spark_json(data)
