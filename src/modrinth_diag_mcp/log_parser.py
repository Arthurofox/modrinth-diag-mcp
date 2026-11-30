"""Deterministic regex/line parser for Minecraft crash reports and latest.log files."""

from __future__ import annotations

import re
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError

from modrinth_diag_mcp.models import CrashAnalysisResult
from modrinth_diag_mcp.security import resolve_game_dir

_MAX_LOG_BYTES = 512 * 1024

_LOG_PREFIX_RE = re.compile(
    r"^(?:\[\d{2}:\d{2}:\d{2}(?:\.\d+)?\]\s*)?(?:\[[^\]]+/(?:INFO|WARN|ERROR|FATAL|DEBUG|TRACE)\]:?\s*)?"
)
_STACK_FRAME_RE = re.compile(
    r"^\s*at\s+(?:[a-z0-9_.]+/)?([A-Za-z0-9_.$]+)\.[A-Za-z0-9_$<>]+\("
)
_CAUSED_BY_RE = re.compile(r"^\s*Caused by:\s*(.+)$")
_EXC_LINE_RE = re.compile(
    r"^\s*(?:[a-z_][a-z0-9_]*\.)+[A-Z][A-Za-z0-9_$]*(?:Error|Exception|Throwable)(?::.*)?$"
)

# Mod ID extraction patterns across Fabric, NeoForge/Forge, and Sponge Mixin logs.
_MOD_PATTERNS = [
    re.compile(r"\bfrom mod ([a-z0-9_-]{2,64})\b", re.IGNORECASE),
    re.compile(r"\bMod '[^']+' \(([a-z0-9_-]{2,64})\)", re.IGNORECASE),
    re.compile(r"\bmod '([a-z0-9_-]{2,64})'", re.IGNORECASE),
    re.compile(r"\bMod ID:\s*'([a-z0-9_-]{2,64})'", re.IGNORECASE),
    re.compile(r"\bRequested by:\s*Mod ID:\s*'([a-z0-9_-]{2,64})'", re.IGNORECASE),
    re.compile(r"\bMod File:.*?/([a-z0-9_-]+?)-\d[^/]*\.jar\b", re.IGNORECASE),
    re.compile(r"\bmixin[./]([a-z0-9_-]{2,64})\b", re.IGNORECASE),
    re.compile(r"([a-z0-9_-]{2,64})-[\d.]+\.jar", re.IGNORECASE),
]

_MIXIN_TARGET_RE = re.compile(
    r"(?:for target|targeting|into)\s+([a-zA-Z0-9_./$]+)", re.IGNORECASE
)
_OOM_RE = re.compile(r"java\.lang\.OutOfMemoryError", re.IGNORECASE)
_MIXIN_RE = re.compile(
    r"(?:MixinTransformerError|InvalidMixinException|MixinApplyError|InjectionError"
    r"|Critical injection failure|Mixin prepare failed|failed to apply mixin)",
    re.IGNORECASE,
)
_MISSING_DEP_RE = re.compile(
    r"(?:Could not find required mod:|Missing or unsupported mandatory dependencies"
    r"|Mod ID:\s*'[^']+',\s*Requested by:|requires any version of"
    r"|requires version\b.*\bof mod\b|Install ['\"][^'\"]+['\"]|MissingModsException)",
    re.IGNORECASE,
)
_VERSION_MISMATCH_RE = re.compile(
    r"(?:Incompatible mod set|is incompatible with|requires version\b.*\bof minecraft"
    r"|NoSuchMethodError|NoSuchFieldError|IncompatibleClassChangeError"
    r"|UnsupportedClassVersionError|NoClassDefFoundError|ModResolutionException)",
    re.IGNORECASE,
)

_JAVA_FQCN_RE = re.compile(
    r"\b((?:com|net|org|me|dev|io|de)\.[a-z0-9_]+\.[a-z0-9_]+(?:\.[a-z0-9_]+)*\.[A-Z][A-Za-z0-9_$]*)"
)

_IGNORED_MOD_IDS = {
    "minecraft",
    "java",
    "mixin",
    "mixins",
    "transformer",
    "injection",
    "processor",
    "throwables",
    "spongepowered",
    "fabricloader",
    "fabric-loader",
    "neoforge",
    "forge",
    "fml",
    "loader",
    "modlauncher",
    "bootstraplauncher",
    "gson",
    "unknown",
    "latest",
    "mods",
}
_IGNORED_CLASS_PREFIXES = (
    "java.",
    "javax.",
    "sun.",
    "jdk.",
    "net.minecraft.",
    "com.mojang.",
    "org.spongepowered.",
    "net.fabricmc.loader.",
    "net.neoforged.fml.",
    "net.minecraftforge.fml.",
    "cpw.mods.",
    "org.lwjgl.",
)


def _strip_log_prefix(line: str) -> str:
    return _LOG_PREFIX_RE.sub("", line.rstrip("\r\n"))


def _classify_crash(text: str) -> str:
    if _OOM_RE.search(text):
        return "oom"
    if _MIXIN_RE.search(text):
        return "mixin_conflict"
    if _MISSING_DEP_RE.search(text):
        return "missing_dep"
    if _VERSION_MISMATCH_RE.search(text):
        return "version_mismatch"
    return "unknown"


def _extract_suspected_mods(cleaned_lines: list[str]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def _add(mod_id: str) -> None:
        norm = mod_id.strip().lower()
        if len(norm) < 2 or norm in _IGNORED_MOD_IDS or norm in seen:
            return
        seen.add(norm)
        found.append(norm)

    for line in cleaned_lines:
        for pat in _MOD_PATTERNS:
            for match in pat.finditer(line):
                _add(match.group(1))
        frame = _STACK_FRAME_RE.match(line)
        if frame:
            cls = frame.group(1)
            if not cls.startswith(_IGNORED_CLASS_PREFIXES):
                parts = cls.split(".")
                if len(parts) >= 4 and parts[0] in ("com", "net", "org", "me", "dev", "io", "de"):
                    _add(parts[2])
        elif _EXC_LINE_RE.match(line) or _CAUSED_BY_RE.match(line):
            for fqcn_match in _JAVA_FQCN_RE.finditer(line):
                cls = fqcn_match.group(1)
                if not cls.startswith(_IGNORED_CLASS_PREFIXES):
                    parts = cls.split(".")
                    if len(parts) >= 4:
                        _add(parts[2])
    return found[:20]


def _extract_failing_class(cleaned_lines: list[str]) -> str | None:
    for line in cleaned_lines:
        m = _MIXIN_TARGET_RE.search(line)
        if m:
            return m.group(1).replace("/", ".")
    for line in cleaned_lines:
        m = _STACK_FRAME_RE.match(line)
        if m:
            cls = m.group(1)
            if not cls.startswith(_IGNORED_CLASS_PREFIXES):
                return cls
    for line in cleaned_lines:
        m = _STACK_FRAME_RE.match(line)
        if m:
            return m.group(1)
    return None


def _extract_root_exception(cleaned_lines: list[str]) -> str:
    caused_by = [m.group(1).strip() for line in cleaned_lines if (m := _CAUSED_BY_RE.match(line))]
    if caused_by:
        return caused_by[-1]

    for line in cleaned_lines:
        if _EXC_LINE_RE.match(line):
            return line.strip()

    for line in cleaned_lines:
        if any(p.search(line) for p in (_OOM_RE, _MIXIN_RE, _MISSING_DEP_RE, _VERSION_MISMATCH_RE)):
            return line.strip()

    for line in cleaned_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("---"):
            return stripped
    return "Unknown failure"


def _select_relevant_lines(cleaned_lines: list[str]) -> list[str]:
    selected: list[str] = []
    seen: set[str] = set()
    in_stack = False
    stack_budget = 0

    for raw in cleaned_lines:
        line = raw.strip()
        if not line:
            in_stack = False
            continue

        is_header = (
            bool(_EXC_LINE_RE.match(line))
            or bool(_CAUSED_BY_RE.match(line))
            or bool(_MIXIN_RE.search(line))
            or bool(_MISSING_DEP_RE.search(line))
            or bool(_VERSION_MISMATCH_RE.search(line))
            or bool(_OOM_RE.search(line))
            or line.startswith(("Description:", "Failure message:", "- Mod "))
        )
        if is_header:
            in_stack = True
            stack_budget = 5
            if line not in seen:
                seen.add(line)
                selected.append(line)
        elif in_stack and stack_budget > 0 and _STACK_FRAME_RE.match(raw):
            stack_budget -= 1
            if line not in seen:
                seen.add(line)
                selected.append(line)
        else:
            in_stack = False

        if len(selected) >= 30:
            break

    if not selected:
        for raw in cleaned_lines:
            line = raw.strip()
            if line:
                selected.append(line)
            if len(selected) >= 20:
                break
    return selected


def parse_crash_log(text: str) -> CrashAnalysisResult:
    """Deterministically extract crash category, suspected mods, root exception, and stack lines."""
    if not text or not text.strip():
        raise ToolError("Crash log text is empty.")

    cleaned_lines = [_strip_log_prefix(line) for line in text.splitlines()]
    joined = "\n".join(cleaned_lines)

    return CrashAnalysisResult(
        crash_category=_classify_crash(joined),  # type: ignore[arg-type]
        suspected_mods=_extract_suspected_mods(cleaned_lines),
        failing_class=_extract_failing_class(cleaned_lines),
        root_exception=_extract_root_exception(cleaned_lines),
        relevant_stacktrace_lines=_select_relevant_lines(cleaned_lines),
    )


def load_latest_log_from_instance(instance_dir: Path) -> str:
    """Read the newest crash report or logs/latest.log from a local instance."""
    game_dir = resolve_game_dir(instance_dir)
    crash_dir = game_dir / "crash-reports"
    candidate: Path | None = None

    if crash_dir.is_dir():
        reports = sorted(
            (p for p in crash_dir.glob("*.txt") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if reports:
            candidate = reports[0]

    if candidate is None:
        latest_log = game_dir / "logs" / "latest.log"
        if latest_log.is_file():
            candidate = latest_log

    if candidate is None:
        raise ToolError(
            f"No crash reports or logs/latest.log found in '{game_dir}'."
        )

    size = candidate.stat().st_size
    with candidate.open("rb") as fh:
        if size > _MAX_LOG_BYTES:
            fh.seek(size - _MAX_LOG_BYTES)
        raw_bytes = fh.read()
    return raw_bytes.decode("utf-8", errors="replace")
