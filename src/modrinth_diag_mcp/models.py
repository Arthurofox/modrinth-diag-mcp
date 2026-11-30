"""Pydantic v2 structured output and input models for modrinth-diag-mcp."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class SearchResultItem(BaseModel):
    """Compact summary of a Modrinth search hit."""

    project_id: str
    slug: str
    title: str
    downloads: int
    client_side: str
    server_side: str
    latest_compatible_version: str | None = None


class SearchResults(BaseModel):
    """Structured output for search_modrinth."""

    results: list[SearchResultItem]


class ProjectDetailsResult(BaseModel):
    """Compact project summary card for get_project_details."""

    project_id: str
    slug: str
    title: str
    description: str
    project_type: str
    categories: list[str]
    downloads: int
    followers: int
    client_side: str
    server_side: str
    license: str | None = None
    source_url: str | None = None
    issues_url: str | None = None
    wiki_url: str | None = None
    body: str
    body_truncated: bool = False


class VersionDependency(BaseModel):
    """Dependency entry for a project version."""

    project_id: str | None = None
    version_id: str | None = None
    dependency_type: Literal["required", "optional", "incompatible", "embedded"]


class ProjectVersionInfo(BaseModel):
    """Compact version metadata with dependency tree."""

    version_id: str
    version_number: str
    game_versions: list[str]
    loaders: list[str]
    dependencies: list[VersionDependency]
    download_url: str | None = None
    sha512: str | None = None


class ProjectVersionsResult(BaseModel):
    """Structured output for get_project_versions."""

    project_id: str
    versions: list[ProjectVersionInfo]


class CompatibleProject(BaseModel):
    """A project with a compatible version for the target MC version and loader."""

    input: str
    project_id: str
    slug: str
    version_id: str
    version_number: str


class MissingDependency(BaseModel):
    """A required dependency missing from the checked project list."""

    required_by: str
    missing_project_id: str


class IncompatiblePair(BaseModel):
    """An explicit incompatibility declared between two projects in the set."""

    project_a: str
    project_b: str


class CompatibilityMatrixResult(BaseModel):
    """Structured output for check_compatibility_matrix."""

    compatible: list[CompatibleProject]
    missing_updates: list[str]
    missing_dependencies: list[MissingDependency]
    explicit_incompatibilities: list[IncompatiblePair]
    unidentified_local_jars: list[str] = Field(default_factory=list)


class CrashAnalysisResult(BaseModel):
    """Structured output for analyze_crash_log."""

    crash_category: Literal[
        "mixin_conflict",
        "missing_dep",
        "version_mismatch",
        "oom",
        "unknown",
    ]
    suspected_mods: list[str]
    failing_class: str | None = None
    root_exception: str
    relevant_stacktrace_lines: list[str]


class TickConsumer(BaseModel):
    """A top CPU/tick consumer extracted from a Spark profile."""

    mod_id: str
    method: str
    percent_tick: float


class ModTickSummary(BaseModel):
    """Mod-level inclusive tick share attributed via Spark classSources."""

    mod_id: str
    percent_tick: float
    top_method: str


class SparkAnalysisResult(BaseModel):
    """Structured output for analyze_spark_profile."""

    tps_avg: float
    mspt_p95: float
    top_tick_consumers: list[TickConsumer]
    top_mods: list[ModTickSummary] = Field(default_factory=list)


class InstanceInfo(BaseModel):
    """Discovered local Minecraft instance metadata."""

    name: str
    path: str
    launcher_type: Literal["prism", "modrinth", "vanilla", "curseforge", "atlauncher"]
    mc_version: str
    loader: str
    loader_version: str
    mod_count: int


class InstanceListResult(BaseModel):
    """Structured output for list_instances."""

    instances: list[InstanceInfo]


class IdentifiedMod(BaseModel):
    """An active mod JAR matched against Modrinth."""

    filename: str
    mod_id: str | None = None
    name: str | None = None
    version: str | None = None
    project_id: str
    slug: str
    version_id: str
    sha512: str
    client_side: str = "unknown"
    server_side: str = "unknown"


class LocalJarInfo(BaseModel):
    """An active mod JAR not found on Modrinth."""

    filename: str
    mod_id: str | None = None
    name: str | None = None
    version: str | None = None
    sha512: str


class MissingDepInfo(BaseModel):
    """A missing required dependency detected during instance inspection."""

    mod_name: str
    missing_dep: str
    source: Literal["modrinth", "metadata"]


class AvailableUpdate(BaseModel):
    """An available update for an installed Modrinth mod."""

    filename: str
    project_id: str
    slug: str
    current_version: str
    latest_version: str
    latest_version_id: str


class InspectModsResult(BaseModel):
    """Structured output for inspect_instance_mods."""

    identified_mods: list[IdentifiedMod]
    unidentified_local_jars: list[LocalJarInfo]
    disabled_mods: list[str]
    missing_required_deps: list[MissingDepInfo]
    available_updates: list[AvailableUpdate]
    client_only_mods: list[str] = Field(default_factory=list)


class ConfigFileListResult(BaseModel):
    """Structured output for list_mod_configs."""

    config_dir: str
    files: list[str]
    total_count: int


class ModConfigResult(BaseModel):
    """Structured output for read_mod_config with line-range pagination."""

    path: str
    format: str
    content: str
    truncated: bool
    total_lines: int
    returned_start_line: int
    returned_end_line: int
    next_start_line: int | None = None


class ModAction(BaseModel):
    """Single mutation action for modify_instance_mods."""

    op: Literal["install", "update", "disable", "enable", "remove"]
    target: str = Field(min_length=1)
    version_id: str | None = None


class AppliedAction(BaseModel):
    """Summary of one planned or applied mod mutation."""

    op: str
    target: str
    detail: str


class ModifyModsResult(BaseModel):
    """Structured output for modify_instance_mods."""

    snapshot_id: str
    applied_actions: list[AppliedAction]
    warnings: list[str]
    dry_run: bool


class RollbackResult(BaseModel):
    """Structured output for rollback_snapshot."""

    restored: bool
    files_reverted: int


class SnapshotInfo(BaseModel):
    """Metadata summary for a stored instance snapshot."""

    snapshot_id: str
    created_at: str
    reason: str


class SnapshotListResult(BaseModel):
    """Structured output for list_snapshots."""

    snapshots: list[SnapshotInfo]


class EditConfigResult(BaseModel):
    """Structured output for edit_mod_config."""

    path: str
    format: str
    snapshot_id: str
    dry_run: bool
    preview_diff: str
    bytes_written: int


class MigratedMod(BaseModel):
    """A mod planned or migrated to a target Minecraft version and loader."""

    slug: str
    old_filename: str
    new_filename: str
    new_version: str


class MigrationResult(BaseModel):
    """Structured output for migrate_instance_version."""

    snapshot_id: str
    dry_run: bool
    target_mc_version: str
    target_loader: str
    upgraded: list[MigratedMod]
    blocked_mods: list[str]
    disabled_mods: list[str]
    unidentified_local_jars: list[str]
    warnings: list[str]


class MrpackModEntry(BaseModel):
    """Single file entry from a Modrinth .mrpack manifest."""

    path: str
    filename: str
    sha1: str | None = None
    sha512: str | None = None
    file_size: int
    download_urls: list[str]
    env_client: str = "required"
    env_server: str = "required"


class MrpackInspectResult(BaseModel):
    """Structured output for inspect_mrpack."""

    name: str
    version_id: str
    summary: str
    mc_version: str
    loader: str
    loader_version: str
    mod_count: int
    client_only_count: int
    server_only_count: int
    overrides_count: int
    mods: list[MrpackModEntry]


class MrpackExportResult(BaseModel):
    """Structured output for export_mrpack."""

    output_path: str
    modrinth_mod_count: int
    override_file_count: int
    total_size_bytes: int
    warnings: list[str]


class BisectResult(BaseModel):
    """Structured output for bisect_crash."""

    step: int
    remaining_suspects: int
    current_disabled_batch: list[str]
    culprit_found: str | None = None
