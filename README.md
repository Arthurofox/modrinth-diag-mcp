# modrinth-mcp

[![PyPI](https://img.shields.io/pypi/v/modrinth-mcp)](https://pypi.org/project/modrinth-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/modrinth-mcp)](https://pypi.org/project/modrinth-mcp/)
[![License](https://img.shields.io/github/license/Arthurofox/modrinth-mcp)](https://github.com/Arthurofox/modrinth-mcp/blob/main/LICENSE)
[![Arthurofox/modrinth-mcp MCP server](https://glama.ai/mcp/servers/Arthurofox/modrinth-mcp/badges/score.svg)](https://glama.ai/mcp/servers/Arthurofox/modrinth-mcp)
[![Listed on mcpservers.org](https://mcpservers.org/badge.svg)](https://mcpservers.org/servers/arthurofox/modrinth-mcp)

Connect Claude, Cursor, or Windsurf to Modrinth and your local Minecraft instances. Parse crash logs and Spark profiles with deterministic rules, inspect installed JARs, migrate modpacks between Minecraft versions, export `.mrpack` archives, and bisect crashes in $O(\log n)$ steps.

No API keys, no Modrinth login, and no required in-game mods. Spark is optional and only comes into play when you pass a Spark link or JSON export.

## Example Prompts

- *"My Prism 1.21.1 instance crashes on launch. Inspect the crash log and pinpoint the mod causing it."*
- *"Analyze `https://spark.lucko.me/<id>`, rank the mods eating MSPT, and preview config tweaks."*
- *"Dry-run migrating my Fabric 1.20.1 instance to 1.21.1 and flag incompatible mods."*
- *"Find client-only mods in this instance and export a `.mrpack`."*

## Runtime Modes

| Mode | Flag | Transport | Exposed Surface | Filesystem Access |
| --- | --- | --- | --- | --- |
| **Local** (default) | `--mode local` | `stdio` | All 18 tools + 4 built-in prompts | Confined to `--allowed-roots` / `MODRINTH_MCP_ALLOWED_ROOTS` (or OS launcher defaults) |
| **Remote** | `--mode remote` | Streamable HTTP (`/mcp`, stateless) | 6 stateless tools + 4 built-in prompts | None |

### Safety Guarantees
- **Path-traversal confinement:** Every local read or write resolves paths and rejects `..`, null bytes, and symlinks or junctions escaping allowed instance roots.
- **Dry-run by default:** `modify_instance_mods`, `edit_mod_config`, and `migrate_instance_version` default to `dry_run=True` and snapshot `mods/` and `config/` (retaining the latest 10 snapshots) before applying changes.
- **SHA-512 verification:** Mod downloads only hit `https://cdn.modrinth.com` and verify against Modrinth's SHA-512 hash before placement.
- **Modrinth rate-limit & cache etiquette:** Sends a unique `User-Agent`, uses batch endpoints (`POST /v2/version_files`, `POST /v2/version_files/update`), enforces a sliding-window rate guard (< 300 req/min), and caches responses in a local SQLite TTL database.
- **SSRF protection (Spark):** Remote URLs in `analyze_spark_profile` only allow `https://spark.lucko.me/<id>`.

---

## Quick Start

```bash
# Run locally via uvx (stdio, all 18 tools + 4 prompts)
uvx modrinth-mcp --mode local

# Or restrict local filesystem access to a specific launcher directory
uvx modrinth-mcp --mode local --allowed-roots "C:\Users\you\AppData\Roaming\ModrinthApp"

# Run stateless remote HTTP server on http://127.0.0.1:8000/mcp (6 tools only)
uvx modrinth-mcp --mode remote --host 0.0.0.0 --port 8000
```

### Optional Docker Deployment (Remote Mode)
```bash
docker build -t modrinth-mcp .
docker run -p 8000:8000 modrinth-mcp
```

### CLI Options
- `--mode {local,remote}` (default: `local`)
- `--allowed-roots [PATH ...]` (overrides `MODRINTH_MCP_ALLOWED_ROOTS`)
- `--host` (default: `127.0.0.1`, remote mode only)
- `--port` (default: `8000`, remote mode only)
- `--user-agent` (default: `MODRINTH_MCP_USER_AGENT` or `Arthurofox/modrinth-mcp/1.0.0`)
- `--cache-db` (default: OS cache directory SQLite file)

---

## Client Configuration Snippets

### Claude Desktop (`claude_desktop_config.json`)
```json
{
  "mcpServers": {
    "modrinth": {
      "command": "uvx",
      "args": ["modrinth-mcp", "--mode", "local"]
    }
  }
}
```

### Claude Code (1-command CLI or `.mcp.json`)
```bash
claude mcp add modrinth -- uvx modrinth-mcp --mode local
```
```json
{
  "mcpServers": {
    "modrinth": {
      "command": "uvx",
      "args": ["modrinth-mcp", "--mode", "local"]
    }
  }
}
```

### Cursor (`.cursor/mcp.json`)
```json
{
  "mcpServers": {
    "modrinth": {
      "command": "uvx",
      "args": ["modrinth-mcp", "--mode", "local"]
    }
  }
}
```

### Windsurf (`~/.codeium/windsurf/mcp_config.json`)
```json
{
  "mcpServers": {
    "modrinth": {
      "command": "uvx",
      "args": ["modrinth-mcp", "--mode", "local"]
    }
  }
}
```

---

## Built-in MCP Prompts
- `fix_crash`: Guided crash diagnosis → inspection → minimal dry-run fix (or `bisect_crash`).
- `upgrade_modpack`: Guided `migrate_instance_version` dry-run → compatibility report → snapshot-backed migration.
- `diagnose_lag`: Guided Spark TPS/MSPT + mod-level bottleneck analysis → config/alternative fixes.
- `prepare_server_pack`: Guided client-only mod audit (`client_only_mods`) → optional `.mrpack` export.

---

## Exposed MCP Tools

### A. Modrinth API Tools (Local + Remote)
1. `search_modrinth`: Search mods, modpacks, or shaders filtered by `mc_version`, `loader`, and `project_type`.
2. `get_project_details`: Compact project summary card (`description`, `categories`, `license`, `wiki_url`, `source_url`, `issues_url`, sides, truncated `body`).
3. `get_project_versions`: List compatible versions and their dependency trees (`required`, `optional`, `incompatible`).
4. `check_compatibility_matrix`: Check version availability, missing required deps, and explicit incompatibilities across slugs, project IDs, SHA-512 hashes, or (in local mode) an entire `instance_path`.

### B. Diagnostic & Log Analysis Tools (Local + Remote)
5. `analyze_crash_log`: Deterministic parser classifying `mixin_conflict`, `missing_dep`, `version_mismatch`, `oom`, or `unknown` from `raw_log_text` (or local `instance_path`).
6. `analyze_spark_profile`: Parse a `https://spark.lucko.me/<id>` URL (or local Spark JSON in local mode) into TPS, 95th-percentile MSPT, leaf hotspots, and mod-attributed inclusive share (`top_mods`).

### C. Local Instance & Modpack Inspection Tools (Local Only)
7. `list_instances`: Auto-discover **Prism Launcher**, **Modrinth App** (legacy & modern `app.db`), **CurseForge App**, **ATLauncher**, and **vanilla `.minecraft`** instances.
8. `inspect_instance_mods`: Hash `mods/*.jar` (SHA-512), read `fabric.mod.json` / `META-INF/neoforge.mods.toml`, batch-resolve via Modrinth, report missing deps, `client_only_mods`, and available updates.
9. `list_mod_configs`: Discover `.toml`, `.json`, `.properties`, `.cfg`, `.yaml` files inside `config/` with optional substring filtering.
10. `read_mod_config`: Read a config file inside `config/` with 15 KB line-range pagination and path-confinement checks.
11. `inspect_mrpack`: Audit a `.mrpack` modpack archive (mods, MC/loader versions, client/server split, overrides count) before installing it.

### D. Safe Mutation, Export & Bisection Tools (Local Only)
12. `edit_mod_config`: Edit files inside `config/` with `dry_run=True` unified diff preview, JSON/TOML syntax validation, and automatic snapshot backup.
13. `modify_instance_mods`: `install` (with transitive `include_required_deps=True` + conflict warnings), `update`, `disable`, `enable`, or `remove` mods with `dry_run=True` default and automatic snapshot backup.
14. `migrate_instance_version`: Batch-migrate an instance's mods to a target Minecraft version and loader (`dry_run=True` default, optional `disable_incompatible=True`, SHA-512 verified downloads, automatic snapshot backup).
15. `export_mrpack`: Export a local instance into a shareable Modrinth `.mrpack` (`modrinth.index.json` + `overrides/config/` + local-only JARs).
16. `list_snapshots`: List available backup snapshots (newest first, auto-pruned to latest 10) with timestamps and reasons.
17. `rollback_snapshot`: Restore `mods/` and `config/` to a prior `snapshot_id`.
18. `bisect_crash`: Stateful $O(\log n)$ binary-search crash isolator (`start`, `report_crashed`, `report_worked`, `abort`) with `pinned_library_mods` and automatic snapshot restore on completion or abort.

---

## Development

```bash
uv sync --extra dev
uv run ruff check src tests
uv run pytest -v           # offline unit + in-memory MCP tests
uv run pytest -m live -v   # live Modrinth API, Spark, HTTP, and stdio tests
```

<!-- mcp-name: io.github.Arthurofox/modrinth-mcp -->
