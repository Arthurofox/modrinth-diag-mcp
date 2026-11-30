"""MCPServer setup with local (11 tools) and remote (5 stateless tools) profiles."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from modrinth_diag_mcp import __version__
from modrinth_diag_mcp.bisector import bisect_crash as run_bisect_crash
from modrinth_diag_mcp.instances import discover_instances
from modrinth_diag_mcp.log_parser import load_latest_log_from_instance, parse_crash_log
from modrinth_diag_mcp.mod_inspector import inspect_instance_mods as run_inspect_instance_mods
from modrinth_diag_mcp.models import (
    BisectResult,
    CompatibilityMatrixResult,
    ConfigFileListResult,
    CrashAnalysisResult,
    EditConfigResult,
    InspectModsResult,
    InstanceListResult,
    MigrationResult,
    ModAction,
    ModConfigResult,
    ModifyModsResult,
    MrpackExportResult,
    MrpackInspectResult,
    ProjectDetailsResult,
    ProjectVersionsResult,
    RollbackResult,
    SearchResults,
    SnapshotListResult,
    SparkAnalysisResult,
)
from modrinth_diag_mcp.modrinth import (
    DEFAULT_USER_AGENT,
    ModrinthClient,
    compute_compatibility_matrix,
)
from modrinth_diag_mcp.mrpack import (
    export_mrpack as run_export_mrpack,
)
from modrinth_diag_mcp.mrpack import (
    inspect_mrpack as run_inspect_mrpack,
)
from modrinth_diag_mcp.mutations import (
    check_instance_compatibility,
)
from modrinth_diag_mcp.mutations import (
    edit_mod_config as run_edit_mod_config,
)
from modrinth_diag_mcp.mutations import (
    list_mod_configs as run_list_mod_configs,
)
from modrinth_diag_mcp.mutations import (
    migrate_instance_version as run_migrate_instance_version,
)
from modrinth_diag_mcp.mutations import (
    modify_instance_mods as run_modify_instance_mods,
)
from modrinth_diag_mcp.mutations import (
    read_mod_config as run_read_mod_config,
)
from modrinth_diag_mcp.security import AllowedRoots, resolve_safe_path
from modrinth_diag_mcp.snapshots import list_snapshots as run_list_snapshots
from modrinth_diag_mcp.snapshots import restore_snapshot
from modrinth_diag_mcp.spark_parser import analyze_spark_source


def create_server(
    *,
    mode: Literal["local", "remote"] = "local",
    allowed_roots: AllowedRoots | None = None,
    user_agent: str = DEFAULT_USER_AGENT,
    cache_path: Path | str | None = None,
    modrinth_client: ModrinthClient | None = None,
    spark_http_client: httpx.AsyncClient | None = None,
) -> MCPServer:
    """Create and configure the Modrinth Diagnostic MCPServer for local or remote mode."""
    owns_modrinth = modrinth_client is None
    client = modrinth_client or ModrinthClient(user_agent=user_agent, cache_path=cache_path)

    owns_spark = spark_http_client is None
    spark_client = spark_http_client or httpx.AsyncClient(
        headers={"User-Agent": user_agent, "Accept": "application/json"},
        timeout=20.0,
    )

    roots = allowed_roots or AllowedRoots.from_args_or_env()

    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if owns_modrinth:
                await client.aclose()
            if owns_spark:
                await spark_client.aclose()

    instructions = (
        "Modrinth diagnostic and Minecraft modpack management server. "
        "Use search_modrinth, get_project_versions, and check_compatibility_matrix for Modrinth lookups; "
        "analyze_crash_log and analyze_spark_profile for deterministic diagnostics."
    )
    if mode == "local":
        instructions += (
            " Local instance tools are enabled within configured allowed roots. "
            "modify_instance_mods defaults to dry_run=True and automatically snapshots before mutating."
        )

    mcp = MCPServer(
        "modrinth-diag-mcp",
        version=__version__,
        instructions=instructions,
        lifespan=lifespan,
    )

    # ------------------------------------------------------------------
    # A. Modrinth API Tools (Local + Remote)
    # ------------------------------------------------------------------

    @mcp.tool()
    async def search_modrinth(
        query: str,
        mc_version: str | None = None,
        loader: Literal["fabric", "neoforge", "forge", "quilt"] | None = None,
        project_type: Literal["mod", "modpack", "shader"] = "mod",
        limit: int = 10,
    ) -> SearchResults:
        """Find mods, modpacks, or shaders on Modrinth filtered by MC version and loader."""
        return await client.search_modrinth(
            query=query,
            mc_version=mc_version,
            loader=loader,
            project_type=project_type,
            limit=limit,
        )

    @mcp.tool()
    async def get_project_details(project_id_or_slug: str) -> ProjectDetailsResult:
        """Fetch a compact Modrinth project summary card (description, links, sides, license, body)."""
        return await client.get_project_details(project_id_or_slug)

    @mcp.tool()
    async def get_project_versions(
        project_id_or_slug: str,
        mc_version: str,
        loader: str,
        featured_only: bool = False,
    ) -> ProjectVersionsResult:
        """List compatible Modrinth versions and exact dependency trees for a project."""
        return await client.get_project_versions(
            project_id_or_slug=project_id_or_slug,
            mc_version=mc_version,
            loader=loader,
            featured_only=featured_only,
        )

    @mcp.tool()
    async def check_compatibility_matrix(
        target_mc_version: str,
        target_loader: str,
        projects: list[str] | None = None,
        instance_path: str | None = None,
    ) -> CompatibilityMatrixResult:
        """Deterministically check version availability, missing required deps, and incompatibilities for projects or a local instance."""
        if instance_path is not None:
            if mode == "remote":
                raise ToolError(
                    "Filesystem access via 'instance_path' is disabled in remote mode; pass 'projects' instead."
                )
            return await check_instance_compatibility(
                instance_path=instance_path,
                target_mc_version=target_mc_version,
                target_loader=target_loader,
                allowed_roots=roots,
                client=client,
            )
        if not projects:
            raise ToolError("Provide either 'projects' or (in local mode) 'instance_path'.")
        return await compute_compatibility_matrix(
            client=client,
            projects=projects,
            target_mc_version=target_mc_version,
            target_loader=target_loader,
        )

    # ------------------------------------------------------------------
    # B. Diagnostic & Log Analysis Tools (Local + Remote for pasted text/URLs)
    # ------------------------------------------------------------------

    @mcp.tool()
    def analyze_crash_log(
        instance_path: str | None = None,
        raw_log_text: str | None = None,
    ) -> CrashAnalysisResult:
        """Deterministically parse a Minecraft crash report or latest.log for root cause and suspected mods."""
        if raw_log_text is not None and raw_log_text.strip():
            return parse_crash_log(raw_log_text)

        if instance_path is not None:
            if mode == "remote":
                raise ToolError(
                    "Filesystem access via 'instance_path' is disabled in remote mode; pass 'raw_log_text' instead."
                )
            inst_dir = resolve_safe_path(instance_path, roots, must_exist=True)
            log_text = load_latest_log_from_instance(inst_dir)
            return parse_crash_log(log_text)

        raise ToolError("Provide either 'raw_log_text' or (in local mode) 'instance_path'.")

    @mcp.tool()
    async def analyze_spark_profile(spark_url_or_file: str) -> SparkAnalysisResult:
        """Parse a Spark profiler URL (https://spark.lucko.me/<id>) or local JSON file."""
        return await analyze_spark_source(
            spark_url_or_file,
            mode=mode,
            allowed_roots=roots if mode == "local" else None,
            http_client=spark_client,
        )

    # ------------------------------------------------------------------
    # Built-in MCP Prompts (Guided Workflows)
    # ------------------------------------------------------------------

    @mcp.prompt()
    def fix_crash(instance_path: str | None = None) -> str:
        """Guided workflow to diagnose and safely fix a Minecraft modpack crash."""
        target = f"for instance `{instance_path}`" if instance_path else "for the user's Minecraft instance"
        return (
            f"Diagnose and fix the crash {target}:\n"
            "1. Call `analyze_crash_log` to extract the crash category, root exception, and suspected mods.\n"
            "2. If local, call `inspect_instance_mods` to check missing dependencies and installed versions.\n"
            "3. Propose the smallest fix (update/disable/config edit) and preview it with `dry_run=True` before applying.\n"
            "4. If the culprit is still unclear, offer `bisect_crash` keeping core library mods pinned."
        )

    @mcp.prompt()
    def upgrade_modpack(instance_path: str, target_mc_version: str) -> str:
        """Guided workflow to check compatibility and migrate an instance to a new Minecraft version."""
        return (
            f"Plan and safely migrate `{instance_path}` to Minecraft `{target_mc_version}`:\n"
            f"1. Call `migrate_instance_version(instance_path='{instance_path}', target_mc_version='{target_mc_version}', dry_run=True)`.\n"
            "2. Report how many mods can upgrade cleanly vs. which ones are blocked or local-only.\n"
            "3. Ask whether to proceed (`dry_run=False`, optionally `disable_incompatible=True`) with automatic snapshot backup."
        )

    @mcp.prompt()
    def diagnose_lag(spark_url_or_file: str) -> str:
        """Guided workflow to pinpoint FPS/TPS bottlenecks from a Spark profiler link or JSON file."""
        return (
            f"Analyze the Spark profile `{spark_url_or_file}`:\n"
            "1. Call `analyze_spark_profile` and summarize TPS, MSPT p95, `top_mods`, and `top_tick_consumers`.\n"
            "2. Recommend concrete config tweaks (using `list_mod_configs` + `read_mod_config` + `edit_mod_config` dry-run if local) or lighter Modrinth alternatives."
        )

    @mcp.prompt()
    def prepare_server_pack(instance_path: str) -> str:
        """Guided workflow to audit client-only mods and prepare a dedicated-server-safe modpack."""
        return (
            f"Audit `{instance_path}` for dedicated server hosting:\n"
            f"1. Call `inspect_instance_mods(instance_path='{instance_path}')` and inspect `client_only_mods` and `missing_required_deps`.\n"
            "2. List every client-only JAR (`server_side == 'unsupported'`) that must be excluded on the server.\n"
            "3. Optionally offer `export_mrpack` to bundle a clean shareable `.mrpack`."
        )

    if mode == "remote":
        return mcp

    # ------------------------------------------------------------------
    # C. Local Instance Inspection Tools (Local Mode Only)
    # ------------------------------------------------------------------

    @mcp.tool()
    def list_instances(launcher_root: str | None = None) -> InstanceListResult:
        """Auto-discover local Minecraft instances from Prism, Modrinth App, CurseForge, ATLauncher, or .minecraft."""
        return InstanceListResult(instances=discover_instances(launcher_root, roots))

    @mcp.tool()
    async def inspect_instance_mods(
        instance_path: str,
        check_updates: bool = False,
    ) -> InspectModsResult:
        """Hash mods/*.jar (SHA-512), read embedded metadata, and batch-resolve via Modrinth."""
        return await run_inspect_instance_mods(
            instance_path=instance_path,
            check_updates=check_updates,
            allowed_roots=roots,
            client=client,
        )

    @mcp.tool()
    def list_mod_configs(
        instance_path: str,
        query: str | None = None,
        limit: int = 200,
    ) -> ConfigFileListResult:
        """List supported config files inside an instance's config/ directory with optional substring filter."""
        return run_list_mod_configs(
            instance_path=instance_path,
            allowed_roots=roots,
            query=query,
            limit=limit,
        )

    @mcp.tool()
    def read_mod_config(
        instance_path: str,
        config_filename: str,
        start_line: int = 1,
        end_line: int | None = None,
    ) -> ModConfigResult:
        """Safely read a .toml/.json/.properties config inside config/ (15KB line-range pagination)."""
        return run_read_mod_config(
            instance_path=instance_path,
            config_filename=config_filename,
            allowed_roots=roots,
            start_line=start_line,
            end_line=end_line,
        )

    # ------------------------------------------------------------------
    # D. Safe Mutation & Bisection Tools (Local Mode Only)
    # ------------------------------------------------------------------

    @mcp.tool()
    def edit_mod_config(
        instance_path: str,
        config_filename: str,
        new_content: str,
        dry_run: bool = True,
    ) -> EditConfigResult:
        """Safely edit a config file inside config/ with JSON/TOML validation, diff preview, and auto-snapshot."""
        return run_edit_mod_config(
            instance_path=instance_path,
            config_filename=config_filename,
            new_content=new_content,
            dry_run=dry_run,
            allowed_roots=roots,
        )

    @mcp.tool()
    async def modify_instance_mods(
        instance_path: str,
        actions: list[ModAction],
        dry_run: bool = True,
        include_required_deps: bool = True,
    ) -> ModifyModsResult:
        """Install, update, disable, enable, or remove mods with automatic snapshot backup and optional dep resolution."""
        return await run_modify_instance_mods(
            instance_path=instance_path,
            actions=actions,
            dry_run=dry_run,
            allowed_roots=roots,
            client=client,
            include_required_deps=include_required_deps,
        )

    @mcp.tool()
    async def migrate_instance_version(
        instance_path: str,
        target_mc_version: str,
        target_loader: str | None = None,
        dry_run: bool = True,
        disable_incompatible: bool = False,
    ) -> MigrationResult:
        """Batch-migrate an instance's mods to a target Minecraft version and loader with automatic snapshot backup."""
        return await run_migrate_instance_version(
            instance_path=instance_path,
            target_mc_version=target_mc_version,
            target_loader=target_loader,
            dry_run=dry_run,
            disable_incompatible=disable_incompatible,
            allowed_roots=roots,
            client=client,
        )

    @mcp.tool()
    def list_snapshots(instance_path: str) -> SnapshotListResult:
        """List available backup snapshots (newest first) for an instance."""
        inst_dir = resolve_safe_path(instance_path, roots, must_exist=True)
        return run_list_snapshots(inst_dir)

    @mcp.tool()
    def rollback_snapshot(instance_path: str, snapshot_id: str) -> RollbackResult:
        """Restore mods/ and config/ to a prior snapshot_id created before mutation/bisection."""
        inst_dir = resolve_safe_path(instance_path, roots, must_exist=True)
        return restore_snapshot(inst_dir, snapshot_id)

    @mcp.tool()
    def inspect_mrpack(mrpack_path: str) -> MrpackInspectResult:
        """Inspect a local Modrinth .mrpack archive (mods, MC/loader versions, client/server split) before installing."""
        return run_inspect_mrpack(mrpack_path=mrpack_path, allowed_roots=roots)

    @mcp.tool()
    async def export_mrpack(
        instance_path: str,
        output_path: str,
        pack_name: str | None = None,
        pack_version: str = "1.0.0",
        include_configs: bool = True,
    ) -> MrpackExportResult:
        """Export a local Minecraft instance to a valid shareable Modrinth .mrpack archive."""
        return await run_export_mrpack(
            instance_path=instance_path,
            output_path=output_path,
            allowed_roots=roots,
            client=client,
            pack_name=pack_name,
            pack_version=pack_version,
            include_configs=include_configs,
        )

    @mcp.tool()
    def bisect_crash(
        instance_path: str,
        action: Literal["start", "report_crashed", "report_worked", "abort"],
        pinned_library_mods: list[str] | None = None,
    ) -> BisectResult:
        """Stateful O(log n) binary-search manager to isolate crashing mods safely."""
        return run_bisect_crash(
            instance_path=instance_path,
            action=action,
            pinned_library_mods=pinned_library_mods or [],
            allowed_roots=roots,
        )

    return mcp
