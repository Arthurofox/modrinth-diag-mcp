# modrinth-diag-mcp

An MCP (Model Context Protocol) server built with the official MCP Python SDK v2 (`MCPServer`) for Modrinth mod/modpack discovery, deterministic Minecraft crash & Spark profiler analysis, local instance inspection, snapshot-backed mod mutations, and $O(\log n)$ crash bisection.

## Runtime Modes

| Mode | Flag | Transport | Exposed Tools | Filesystem Access |
| --- | --- | --- | --- | --- |
| **Local** (default) | `--mode local` | `stdio` | All 14 tools | Strictly confined to `--allowed-roots` / `MODRINTH_MCP_ALLOWED_ROOTS` (or OS launcher defaults) |
| **Remote** | `--mode remote` | Streamable HTTP (`/mcp`, stateless) | 5 stateless tools only | None |

> **Zero extra mods required:** Users do **not** need Spark (or any other mod) installed to use this MCP. `analyze_spark_profile` is completely optional and only used when you already have a Spark link or JSON export.

### Safety Guarantees
- **Path-traversal confinement:** Every local read/write resolves paths and rejects `..`, null bytes, and symlinks escaping allowed instance roots.
- **Dry-run by default:** `modify_instance_mods` defaults to `dry_run=True` and automatically creates a snapshot of `mods/` and `config/` before applying mutations.
- **SHA-512 verification:** Mod downloads are restricted to `https://cdn.modrinth.com` and verified against Modrinth's SHA-512 hash before placement.
- **Modrinth rate-limit & cache etiquette:** Uses a unique `User-Agent`, batch endpoints (`POST /v2/version_files`, `POST /v2/version_files/update`), a sliding-window rate guard (< 300 req/min), and a local SQLite TTL cache.
- **SSRF protection (Spark):** Remote URLs in `analyze_spark_profile` only allow `https://spark.lucko.me/<id>`.

---

## Quick Start

```bash
# Run locally via uvx (stdio, all 11 tools)
uvx modrinth-diag-mcp --mode local

# Or restrict local filesystem access explicitly
uvx modrinth-diag-mcp --mode local --allowed-roots "C:\Users\you\AppData\Roaming\PrismLauncher\instances"

# Run stateless remote HTTP server on http://127.0.0.1:8000/mcp (5 tools only)
uvx modrinth-diag-mcp --mode remote --host 0.0.0.0 --port 8000
```

### CLI Options
- `--mode {local,remote}` (default: `local`)
- `--allowed-roots [PATH ...]` (overrides `MODRINTH_MCP_ALLOWED_ROOTS`)
- `--host` (default: `127.0.0.1`, remote mode only)
- `--port` (default: `8000`, remote mode only)
- `--user-agent` (default: `MODRINTH_MCP_USER_AGENT` or `modrinth-diag-mcp/0.1.0`)
- `--cache-db` (default: OS cache directory SQLite file)

---

## Client Configuration Snippets

### Claude Desktop (`claude_desktop_config.json`)
```json
{
  "mcpServers": {
    "modrinth-diag": {
      "command": "uvx",
      "args": ["modrinth-diag-mcp", "--mode", "local"]
    }
  }
}
```

### Claude Code (`.mcp.json` or `claude mcp add`)
```json
{
  "mcpServers": {
    "modrinth-diag": {
      "command": "uvx",
      "args": ["modrinth-diag-mcp", "--mode", "local"]
    }
  }
}
```

### Cursor (`.cursor/mcp.json`)
```json
{
  "mcpServers": {
    "modrinth-diag": {
      "command": "uvx",
      "args": ["modrinth-diag-mcp", "--mode", "local"]
    }
  }
}
```

### Windsurf (`~/.codeium/windsurf/mcp_config.json`)
```json
{
  "mcpServers": {
    "modrinth-diag": {
      "command": "uvx",
      "args": ["modrinth-diag-mcp", "--mode", "local"]
    }
  }
}
```

---

## Exposed MCP Tools

### A. Modrinth API Tools (Local + Remote)
1. `search_modrinth` — Search mods, modpacks, or shaders filtered by `mc_version`, `loader`, and `project_type`.
2. `get_project_versions` — List compatible versions and their dependency trees (`required`, `optional`, `incompatible`).
3. `check_compatibility_matrix` — Check version availability, missing required dependencies, and explicit incompatibilities across slugs, project IDs, SHA-512 hashes, or (in local mode) an entire `instance_path`.

### B. Diagnostic & Log Analysis Tools (Local + Remote)
4. `analyze_crash_log` — Deterministic parser classifying `mixin_conflict`, `missing_dep`, `version_mismatch`, `oom`, or `unknown` from `raw_log_text` (or local `instance_path`).
5. `analyze_spark_profile` — Parse a `https://spark.lucko.me/<id>` URL (or local Spark JSON in local mode) into TPS, 95th-percentile MSPT, and top tick-consuming methods.

### C. Local Instance Inspection Tools (Local Only)
6. `list_instances` — Auto-discover Prism Launcher, Modrinth App (`app.db` / `profile.json`), and vanilla `.minecraft` instances.
7. `inspect_instance_mods` — Hash `mods/*.jar` (SHA-512), read `fabric.mod.json` / `META-INF/neoforge.mods.toml`, batch-resolve via Modrinth, report missing deps and available updates.
8. `read_mod_config` — Safely read `.toml`, `.json`, `.properties`, `.cfg`, `.yaml` files inside `config/` with 15 KB line-range pagination.

### D. Safe Mutation & Bisection Tools (Local Only)
9. `edit_mod_config` — Safely edit `.toml`/`.json`/`.properties` files inside `config/` with `dry_run=True` diff preview, JSON/TOML syntax validation, and automatic snapshot backup.
10. `modify_instance_mods` — `install` (with transitive `include_required_deps=True` + conflict warnings), `update`, `disable`, `enable`, or `remove` mods with `dry_run=True` default and automatic snapshot backup.
11. `migrate_instance_version` — Batch-migrate an instance's mods to a target Minecraft version and loader (`dry_run=True` default, optional `disable_incompatible=True`, SHA-512 verified downloads, automatic snapshot backup).
12. `list_snapshots` — List available backup snapshots (newest first, auto-pruned to latest 10) with timestamps and reasons.
13. `rollback_snapshot` — Restore `mods/` and `config/` to a prior `snapshot_id`.
14. `bisect_crash` — Stateful $O(\log n)$ binary-search crash isolator (`start`, `report_crashed`, `report_worked`, `abort`) with `pinned_library_mods` and automatic snapshot restore on completion or abort.

---

## Development

```bash
uv sync --extra dev
uv run pytest -v
uv run ruff check src tests
```
