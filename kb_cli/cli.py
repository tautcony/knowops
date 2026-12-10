"""Main Typer CLI entry point for kb-cli."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import typer

from kb_cli import __version__
from kb_cli.core import agent_profiles
from kb_cli.core.agent_install import InstallScope, install_project_agents
from kb_cli.core.search.code_ast import query_ast
from kb_cli.core.config import init_workspace, require_workspace
from kb_cli.core.extraction.queue import (
    cancel_job,
    get_job_status,
    list_jobs,
    retry_job,
    submit_job,
)
from kb_cli.core.extraction.tui import run_worker_tui
from kb_cli.core.extraction.publication import merge_extraction_job
from kb_cli.core.extraction.worker import (
    normalize_server_url,
    run_remote_worker,
    run_worker,
)
from kb_cli.core.envelope import EXIT_ERROR, EXIT_OK, KBError, emit_response
from kb_cli.core.search.index import get_generation_id, run_index
from kb_cli.core.search.knowledge_graph import (
    edge_reviews_warning,
    get_unresolved_references,
    query_edges,
    query_paths,
    validate_graph_query,
)
from kb_cli.core.db import open_index_db
from kb_cli.core.install import install_standalone
from kb_cli.core.pipeline.ingest import ingest_items
from kb_cli.core.lock import workspace_lock
from kb_cli.core.logging import setup_logging
from kb_cli.core.pipeline.merge_review import merge_doc, review_doc
from kb_cli.core.pipeline.meta import apply_meta_items
from kb_cli.core.pipeline.normalize import normalize_items
from kb_cli.core.pipeline.runner import run_pipeline
from kb_cli.core.search.query import browse_docs, expand_doc, fetch_doc, search_docs
from kb_cli.core.skills_release import DEFAULT_SKILLS_DIR, release_agent_skills, sync_agents_md
from kb_cli.core.pipeline.sources import add_source, compute_degraded_sources, get_source_status, list_sources
from kb_cli.core.pipeline.sync import sync_sources
from kb_cli.core.pipeline.update import update_document
from kb_cli.core.pipeline.validate import validate_docs
from kb_cli.core.pipeline.retag import retag_docs
from kb_cli.core.search.query import tag_facets
from kb_cli.core.tags import list_tag_catalog


@dataclass
class CLIContext:
    root: Path
    json_mode: bool = False
    verbose: bool = False


app = typer.Typer(
    name="kb-cli",
    help="File-First Knowledge Base CLI with AST and Scoped Ripgrep Search.",
    no_args_is_help=True,
)
source_app = typer.Typer(help="Manage data sources in kb/sources/registry.yaml.", no_args_is_help=True)
pipeline_app = typer.Typer(help="Run full governance pipeline.", no_args_is_help=True)
extract_app = typer.Typer(help="Manage asynchronous Agent knowledge extraction jobs.", no_args_is_help=True)
skills_app = typer.Typer(help="Manage read-only Agent query skills and AGENTS.md instructions.", no_args_is_help=True)
tags_app = typer.Typer(help="Inspect and re-evaluate namespaced tags.", no_args_is_help=True)
app.add_typer(source_app, name="source")
app.add_typer(skills_app, name="skills")
app.add_typer(tags_app, name="tags")
app.add_typer(pipeline_app, name="pipeline")
app.add_typer(extract_app, name="extract")


def _show_version(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def main_callback(
    ctx: typer.Context,
    root: Path = typer.Option(
        Path("."),
        "--root",
        help="Workspace root directory.",
    ),
    json_mode: bool = typer.Option(
        False,
        "--json",
        help="Output structured JSON envelope.",
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help="Print debug logs. Long-running commands also write them to <workspace>/.kb-cli/logs/kb-cli.log.",
    ),
    version: bool = typer.Option(
        False, "--version", callback=_show_version, is_eager=True, help="Show the kb-cli version.",
    ),
) -> None:
    ctx.obj = CLIContext(root=root, json_mode=json_mode, verbose=verbose)


def _resolve_ctx(ctx: typer.Context, root_opt: Path | None, json_opt: bool) -> tuple[Path, bool]:
    obj: CLIContext = ctx.obj or CLIContext(root=Path("."), json_mode=False)
    if root_opt is not None:
        root = root_opt
    elif obj.root != Path("."):
        root = obj.root
    else:
        env_root = os.environ.get("KB_CLI_ROOT", "").strip()
        root = Path(env_root) if env_root else obj.root
    json_mode = obj.json_mode or json_opt
    return root, json_mode


def _verbose(ctx: typer.Context, local: bool = False) -> bool:
    """Report whether debug logging was requested, globally or on the subcommand."""
    obj: CLIContext | None = ctx.obj
    return local or (bool(obj.verbose) if obj is not None else False)


def _run_command(
    *,
    command_name: str,
    json_mode: bool,
    fn: Callable[[], tuple[dict[str, Any], str]],
    generation_id: int | None = None,
    degraded_sources: list[dict[str, Any]] | None = None,
    warnings: list[str] | None = None,
) -> None:
    try:
        data, human_text = fn()
        emit_response(
            json_mode=json_mode,
            command=command_name,
            ok=True,
            generation_id=generation_id,
            degraded_sources=degraded_sources,
            data=data,
            warnings=warnings,
            errors=[],
            human_text=human_text,
            exit_code=EXIT_OK,
        )
    except KBError as exc:
        emit_response(
            json_mode=json_mode,
            command=command_name,
            ok=False,
            generation_id=generation_id,
            degraded_sources=degraded_sources,
            data=exc.details or {},
            warnings=warnings,
            errors=[exc.to_dict()],
            human_text=None,
            exit_code=exc.exit_code,
        )
    except typer.Exit:
        raise
    except Exception as exc:
        err = KBError(code="RUNTIME_ERROR", message=str(exc), exit_code=EXIT_ERROR)
        emit_response(
            json_mode=json_mode,
            command=command_name,
            ok=False,
            generation_id=generation_id,
            degraded_sources=degraded_sources,
            data={},
            warnings=warnings,
            errors=[err.to_dict()],
            human_text=None,
            exit_code=EXIT_ERROR,
        )


@app.command("install")
def cmd_install(
    ctx: typer.Context,
    agents: list[str] | None = typer.Option(
        None,
        "--agent",
        metavar="|".join(agent_profiles.AGENT_PROFILES),
        help="Agent to configure. Repeat to select multiple.",
    ),
    scope: InstallScope | None = typer.Option(None, "--scope", help="Configure this project or all projects."),
    install_cli: bool | None = typer.Option(
        None, "--install-cli/--no-install-cli", help="Place the extracted executable in the command directory.",
    ),
    kb_opt: Path | None = typer.Option(
        None, "--kb", help="Standalone knowledge base directory to bind in MCP configuration.",
    ),
    root_opt: Path | None = typer.Option(None, "--root", help="Host project directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Set up read-only skills and MCP for Agents."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        interactive = not json_mode and sys.stdin.isatty() and sys.stdout.isatty()
        if not interactive:
            if not agents:
                choices = ", ".join(agent_profiles.AGENT_PROFILES)
                raise KBError("AGENT_SELECTION_REQUIRED", f"Select Agents with --agent: {choices}.")
            return install_project_agents(
                root,
                agents,
                kb_root=kb_opt,
                scope=scope or InstallScope.PROJECT,
                install_cli=bool(install_cli),
            )

        from kb_cli.core.agent_install_tui import run_install_wizard

        result = run_install_wizard(root.resolve(), agents, scope, install_cli)
        if result is None:
            raise typer.Exit()
        return result

    _run_command(command_name="install", json_mode=json_mode, fn=_exec)


@app.command(
    "_install-binary",
    hidden=True,
    epilog="Use KB_CLI_INSTALL_DIR to set the install directory and KB_CLI_BIN_DIR on macOS or Linux.",
)
def cmd_install_binary(
    ctx: typer.Context,
    check: bool = typer.Option(False, "--check", help="Show the installed and bundled versions."),
    uninstall: bool = typer.Option(False, "--uninstall", help="Remove the active installation."),
) -> None:
    """Install the extracted standalone executable."""
    _, json_mode = _resolve_ctx(ctx, None, False)
    _run_command(command_name="install", json_mode=json_mode, fn=lambda: install_standalone(check=check, uninstall=uninstall))


@app.command("init")
def cmd_init(
    ctx: typer.Context,
    target_arg: Path | None = typer.Argument(None, help="New directory to initialize as a standalone KB repository."),
    dir_path: Path | None = typer.Option(None, "--dir", help="New directory to initialize as a standalone KB repository."),
    skills_dir: str = typer.Option(DEFAULT_SKILLS_DIR, "--skills-dir", help="Relative directory for read-only Agent query skills."),
    skills: bool = typer.Option(False, "--skills/--no-skills", help="Release read-only Agent query skills and update AGENTS.md inside the KB repository."),
    git_init: bool = typer.Option(True, "--git/--no-git", help="Initialize an independent Git repository inside the KB directory."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Initialize a standalone knowledge base repository in a new directory."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)
    target = target_arg if target_arg is not None else (dir_path if dir_path is not None else root)

    def _exec() -> tuple[dict[str, Any], str]:
        data = init_workspace(target, release_skills=skills, skills_dir=skills_dir, git_init=git_init)
        text = f"Initialized standalone KB repository at {data['root']} (created: {len(data['created'])}, git: {data['git_initialized']})"
        return data, text

    _run_command(command_name="init", json_mode=json_mode, fn=_exec)


@skills_app.command("update")
def cmd_skills_update(
    ctx: typer.Context,
    skills_dir: str = typer.Option(DEFAULT_SKILLS_DIR, "--skills-dir", help="Relative directory for read-only Agent query skills."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Update released read-only Agent query skills and refresh the AGENTS.md managed block."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        skills_res = release_agent_skills(ws, skills_dir=skills_dir, overwrite=True)
        agents_status = sync_agents_md(ws, skills_dir=skills_dir)
        data = {**skills_res, "agents_md": agents_status}
        text = (
            f"Skills updated in {skills_dir}: "
            f"released={len(skills_res['released'])}, updated={len(skills_res['updated'])}, "
            f"preserved={len(skills_res['preserved'])}, AGENTS.md={agents_status}"
        )
        return data, text

    _run_command(command_name="skills update", json_mode=json_mode, fn=_exec)


@source_app.command("list")
def cmd_source_list(
    ctx: typer.Context,
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """List all registered sources and their sync watermarks."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=False):
            items = list_sources(ws)
        lines = [f"- {s['source_id']} ({s['source_type']}) pending={s['pending_count']} failed={s['failed_count']}" for s in items]
        return {"sources": items}, "\n".join(lines) if lines else "No sources registered."

    _run_command(command_name="source list", json_mode=json_mode, fn=_exec)


@source_app.command("add")
def cmd_source_add(
    ctx: typer.Context,
    source_id: str = typer.Option(..., "--id", help="Unique source identifier."),
    source_type: str = typer.Option(..., "--type", help="Source type: git, local_dir, or upload."),
    url: str | None = typer.Option(None, "--url", help="Git repository URL."),
    branch: str = typer.Option("main", "--branch", help="Git branch."),
    auth_env: str | None = typer.Option(None, "--auth-env", help="Environment variable for Git credentials."),
    sparse_path: list[str] = typer.Option([], "--sparse-path", help="Sparse checkout path (repeatable)."),
    path: str | None = typer.Option(None, "--path", help="Local directory, local git repo, or upload directory path."),
    category: str | None = typer.Option(None, "--category", help="Default category for path mapping."),
    scenario: str | None = typer.Option(None, "--scenario", help="Default scenario for path mapping."),
    owner: str | None = typer.Option(None, "--owner", help="Default owner for path mapping."),
    glob: str = typer.Option("**/*", "--glob", help="Glob pattern for default path mapping."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Register a git, local_dir, or upload source in kb/sources/registry.yaml."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=True):
            entry = add_source(
                ws,
                source_id=source_id,
                source_type=source_type,
                url=url,
                branch=branch,
                auth_env=auth_env,
                sparse_paths=sparse_path or None,
                path=path,
                category=category,
                scenario=scenario,
                owner=owner,
                glob=glob,
            )
        return {"source": entry}, f"Added source '{source_id}' ({source_type})."

    _run_command(command_name="source add", json_mode=json_mode, fn=_exec)


@source_app.command("status")
def cmd_source_status(
    ctx: typer.Context,
    source_id: str | None = typer.Option(None, "--source", help="Filter by source_id."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Query sync watermarks and queue counts for sources."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec(ws: Path) -> tuple[dict[str, Any], str]:
        statuses = get_source_status(ws, source_id=source_id)
        lines = [
            f"{s['source_id']}: fetched={s['fetched_commit_sha']} processed={s['processed_commit_sha']} "
            f"pending={s['pending_count']} failed={s['failed_count']} unsupported={s['unsupported_count']}"
            for s in statuses
        ]
        return {"sources": statuses}, "\n".join(lines) if lines else "No sources registered."

    _run_read_query(command_name="source status", json_mode=json_mode, root=root, fn=_exec)


@app.command("sync")
def cmd_sync(
    ctx: typer.Context,
    repo: str | None = typer.Option(None, "--repo", help="Git source_id to sync."),
    source: str | None = typer.Option(None, "--source", help="Source_id to sync."),
    all_sources: bool = typer.Option(False, "--all", help="Sync all registered sources."),
    ref: str | None = typer.Option(None, "--ref", help="Read-only Git ref/tag/sha snapshot."),
    full: bool = typer.Option(False, "--full", help="Force full rescan."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Sync Git repositories and local directories into kb/sources/sync-state.json."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)
    target_source = repo or source
    if all_sources:
        target_source = None

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=True):
            rep = sync_sources(ws, source_id=target_source, ref=ref, full=full)
        text = f"Synced {len(rep['sources'])} source(s): queued={rep['total_queued']}, unsupported={len(rep['unsupported'])}"
        return rep, text

    _run_command(command_name="sync", json_mode=json_mode, fn=_exec)


@app.command("ingest")
def cmd_ingest(
    ctx: typer.Context,
    changed: bool = typer.Option(True, "--changed/--all", help="Ingest pending/failed items."),
    doc_id: str | None = typer.Option(None, "--doc", help="Ingest a specific doc_id."),
    path: Path | None = typer.Option(None, "--path", help="Ingest a specific file path."),
    doc_type: str | None = typer.Option(None, "--type", help="Category/scenario type (e.g. code/java) for --path ingestion."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Parse whitelisted plain-text files with pre-persistence redaction and AST extraction."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=True):
            res = ingest_items(ws, changed=changed, doc_id=doc_id, path=path, doc_type=doc_type)
        text = f"Ingested {res['processed']} doc(s), redactions={res['redactions']}, failed={len(res['failed'])}"
        return res, text

    _run_command(command_name="ingest", json_mode=json_mode, fn=_exec)


@app.command("update")
def cmd_update(
    ctx: typer.Context,
    doc_id: str = typer.Argument(..., help="Existing doc_id to update."),
    file: Path = typer.Option(..., "--file", help="Path to the new source file."),
    force: bool = typer.Option(False, "--force", help="Force overwrite even if lock_human_edits is true."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Explicitly replace a document's source file, archiving the prior raw source."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=True):
            res = update_document(ws, doc_id=doc_id, new_file=file, force=force)
        return res, f"Updated '{doc_id}' (archived_to={res.get('archived_to')}, forced={force})."

    _run_command(command_name="update", json_mode=json_mode, fn=_exec)


@app.command("normalize")
def cmd_normalize(
    ctx: typer.Context,
    changed: bool = typer.Option(True, "--changed/--all", help="Normalize staged items."),
    doc_id: str | None = typer.Option(None, "--doc", help="Normalize a specific doc_id."),
    reprocess: bool = typer.Option(False, "--reprocess", help="Reprocess existing doc.md."),
    category: str | None = typer.Option(None, "--category", help="Comma-separated category filter."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Deterministically normalize staged documents into standard Markdown."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)
    cats = [c.strip() for c in category.split(",") if c.strip()] if category else None

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=True):
            res = normalize_items(ws, changed=changed, doc_id=doc_id, reprocess=reprocess, categories=cats)
        return res, f"Normalized {res['normalized']} doc(s)."

    _run_command(command_name="normalize", json_mode=json_mode, fn=_exec)


@app.command("meta")
def cmd_meta(
    ctx: typer.Context,
    changed: bool = typer.Option(True, "--changed/--all", help="Process changed docs."),
    doc_id: str | None = typer.Option(None, "--doc", help="Process a specific doc_id."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Extract/refresh doc.meta.json (preserving curated) and handle human-lock .proposed isolation."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=True):
            res = apply_meta_items(ws, changed=changed, doc_id=doc_id, validate=True)
        return res, f"Meta updated={len(res['updated'])}, proposed={len(res['proposed'])}"

    _run_command(command_name="meta", json_mode=json_mode, fn=_exec)


@app.command("merge")
def cmd_merge(
    ctx: typer.Context,
    doc_id: str = typer.Argument(..., help="Target doc_id with .proposed changes or pending extraction job."),
    diff: bool = typer.Option(False, "--diff", help="Show unified diff between doc.md and doc.md.proposed."),
    accept_proposed: bool = typer.Option(False, "--accept-proposed", help="Accept .proposed changes."),
    keep_human: bool = typer.Option(False, "--keep-human", help="Reject .proposed and record ignored hash."),
    job_id: str | None = typer.Option(None, "--job", help="Extraction job_id to merge or reject."),
    expected_revision: int | None = typer.Option(None, "--expected-revision", help="Expected document revision for optimistic check."),
    reject: bool = typer.Option(False, "--reject", help="Reject extraction job candidate."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Resolve human-locked .proposed merge conflicts or merge a pending extraction job."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=not diff):
            if job_id:
                res = merge_extraction_job(
                    ws,
                    doc_id=doc_id,
                    job_id=job_id,
                    expected_revision=expected_revision,
                    reject=reject,
                )
            else:
                res = merge_doc(
                    ws,
                    doc_id=doc_id,
                    diff=diff,
                    accept_proposed=accept_proposed,
                    keep_human=keep_human,
                )
        text = res.get("diff") or f"Merge {res['action']} completed for {doc_id} (revision={res.get('revision')})."
        return res, text

    _run_command(command_name="merge", json_mode=json_mode, fn=_exec)


@app.command("review")
def cmd_review(
    ctx: typer.Context,
    doc_id: str = typer.Argument(..., help="Target doc_id to review."),
    status: str | None = typer.Option(None, "--status", help="draft|reviewed|published|deprecated"),
    note: str | None = typer.Option(None, "--note", help="Curated review note."),
    owner: str | None = typer.Option(None, "--owner", help="Governance owner."),
    lock: bool = typer.Option(False, "--lock", help="Enable lock_human_edits."),
    unlock: bool = typer.Option(False, "--unlock", help="Disable lock_human_edits."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Update document governance status, owner, curated note, or human lock."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=True):
            res = review_doc(
                ws,
                doc_id=doc_id,
                status=status,
                note=note,
                owner=owner,
                lock=lock,
                unlock=unlock,
            )
        return res, f"Reviewed {doc_id}: status={res['status']} lock={res['lock_human_edits']} rev={res['revision']}"

    _run_command(command_name="review", json_mode=json_mode, fn=_exec)


@app.command("validate")
def cmd_validate(
    ctx: typer.Context,
    doc_id: str | None = typer.Option(None, "--doc", help="Validate a specific doc_id."),
    strict: bool = typer.Option(False, "--strict", help="Strict validation mode."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Validate doc.meta.json, taxonomy, sections, relations, and redaction in read-only mode."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=False):
            rep = validate_docs(ws, doc_id=doc_id, strict=strict)
        return rep, f"Validation passed ({rep['checked_docs']} doc(s) checked)."

    _run_command(command_name="validate", json_mode=json_mode, fn=_exec)


@app.command("index")
def cmd_index(
    ctx: typer.Context,
    doc_id: str | None = typer.Option(None, "--doc", help="Index a specific doc_id."),
    rebuild: bool = typer.Option(False, "--rebuild", help="Rebuild index.sqlite and catalog.json from kb/docs/."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Refresh SQLite index and AST in a single transaction and export catalog.json."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)
    warnings: list[str] = []

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=True):
            rep = run_index(ws, doc_id=doc_id, rebuild=rebuild, on_progress=(None if json_mode else typer.echo))
        # Index-time warnings belong in the envelope rather than the report payload.
        warnings.extend(rep.pop("warnings", []))
        return rep, f"Indexed {rep['indexed_docs']} doc(s), gen={rep['generation_id']}, symbols={rep['code_symbols']}, edges={rep['code_edges']}"

    _run_command(command_name="index", json_mode=json_mode, fn=_exec, warnings=warnings)


@app.command("migrate-relations")
def cmd_migrate_relations(
    ctx: typer.Context,
    drop_legacy_drafts: bool = typer.Option(False, "--drop-legacy-drafts", help="Drop legacy unconfirmed status='draft' entries from doc.meta.json relations[]."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview migration changes without modifying files."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Strip legacy status fields (and optional draft entries) from doc.meta.json relations[]."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        from kb_cli.core.search.knowledge_graph import migrate_legacy_relations

        ws = require_workspace(root)
        if dry_run:
            with workspace_lock(ws, exclusive=False):
                rep = migrate_legacy_relations(ws, drop_legacy_drafts=drop_legacy_drafts, dry_run=True)
        else:
            with workspace_lock(ws, exclusive=True):
                rep = migrate_legacy_relations(ws, drop_legacy_drafts=drop_legacy_drafts, dry_run=False)
        prefix = "[DRY-RUN] " if dry_run else ""
        return (
            rep,
            f"{prefix}Migrated {rep['modified_docs']}/{rep['scanned_docs']} doc(s): "
            f"stripped_status={rep['stripped_status_count']}, dropped_drafts={rep['dropped_draft_count']}",
        )

    _run_command(command_name="migrate-relations", json_mode=json_mode, fn=_exec)


@app.command("migrate-inline-extractions")
def cmd_migrate_inline_extractions(
    ctx: typer.Context,
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview inline extraction cleanup without modifying files."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Strip legacy inline extraction marker blocks from pre-v1.1 doc.md files."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        from kb_cli.core.extraction.publication import migrate_inline_extractions

        ws = require_workspace(root)
        if dry_run:
            with workspace_lock(ws, exclusive=False):
                rep = migrate_inline_extractions(ws, dry_run=True)
        else:
            with workspace_lock(ws, exclusive=True):
                rep = migrate_inline_extractions(ws, dry_run=False)
        prefix = "[DRY-RUN] " if dry_run else ""
        return (
            rep,
            f"{prefix}Migrated {rep['modified_docs']}/{rep['scanned_docs']} doc(s).",
        )

    _run_command(command_name="migrate-inline-extractions", json_mode=json_mode, fn=_exec)


@pipeline_app.command("run")
def cmd_pipeline_run(
    ctx: typer.Context,
    source_id: str | None = typer.Option(None, "--source", help="Run pipeline for a specific source_id."),
    all_sources: bool = typer.Option(False, "--all", help="Run pipeline for all registered sources."),
    full: bool = typer.Option(False, "--full", help="Force full rescan."),
    with_llm: bool = typer.Option(False, "--with-llm", help="Auto-enqueue extraction jobs after deterministic ingestion."),
    profile: str | None = typer.Option(None, "--profile", help="Explicit extraction profile ID when --with-llm is set."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Run sync, ingest, candidate validation, and indexing, with optional extraction."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)
    target_source = None if all_sources else source_id

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        rep = run_pipeline(ws, source_id=target_source, full=full, with_llm=with_llm, profile=profile)
        idx = rep["index"]
        return rep, f"Pipeline complete: gen={idx['generation_id']}, docs={idx['indexed_docs']}, symbols={idx['code_symbols']}"

    _run_command(command_name="pipeline run", json_mode=json_mode, fn=_exec)


@extract_app.command("submit")
def cmd_extract_submit(
    ctx: typer.Context,
    doc_id: str = typer.Argument(..., help="Target doc_id to extract."),
    profile: str | None = typer.Option(None, "--profile", help="Extraction profile ID (overrides taxonomy binding)."),
    ref: list[str] = typer.Option([], "--ref", help="Reference doc_id to include in snapshot (repeatable)."),
    rerun: bool = typer.Option(False, "--rerun", help="Force re-submission even if already current."),
    idempotency_key: str | None = typer.Option(None, "--idempotency-key", help="Optional idempotency key."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Submit an asynchronous knowledge extraction job for a document."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=False):
            res = submit_job(
                ws,
                doc_id=doc_id,
                profile_id=profile,
                ref_doc_ids=ref or None,
                rerun=rerun,
                idempotency_key=idempotency_key,
            )
        if not res.get("accepted"):
            return res, f"Skipped extraction for {doc_id}: {res.get('reason')}"
        return res, f"Submitted job {res['job_id']} for {doc_id} (status={res['status']}, profile={res['profile_id']})."

    _run_command(command_name="extract submit", json_mode=json_mode, fn=_exec)


@extract_app.command("list")
def cmd_extract_list(
    ctx: typer.Context,
    doc_id: str | None = typer.Option(None, "--doc", help="Filter by doc_id."),
    status: str | None = typer.Option(None, "--status", help="Filter by job status."),
    limit: int = typer.Option(50, "--limit", help="Maximum jobs to return."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """List extraction jobs and worker heartbeats."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        res = list_jobs(ws, doc_id=doc_id, status=status, limit=limit)
        lines = [f"- {j['job_id']} doc={j['doc_id']} status={j['status']} profile={j['profile_id']}" for j in res["jobs"]]
        return res, "\n".join(lines) if lines else "No extraction jobs found."

    _run_command(command_name="extract list", json_mode=json_mode, fn=_exec)


@extract_app.command("status")
def cmd_extract_status(
    ctx: typer.Context,
    job_id: str = typer.Argument(..., help="Job ID to inspect."),
    after_event: int = typer.Option(0, "--after-event", help="Only return events after this event_id."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Show extraction job status and stage events."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        res = get_job_status(ws, job_id, after_event=after_event)
        return res, f"Job {res['job_id']}: status={res['status']} phase={res['phase']} attempt={res['attempt']}/{res['max_attempts']}"

    _run_command(command_name="extract status", json_mode=json_mode, fn=_exec)


@extract_app.command("retry")
def cmd_extract_retry(
    ctx: typer.Context,
    job_id: str = typer.Argument(..., help="Failed or cancelled job_id to retry."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Retry a failed or cancelled extraction job using its original snapshot."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        res = retry_job(ws, job_id)
        return res, f"Retried {job_id} -> new job {res['job_id']} (status={res['status']})."

    _run_command(command_name="extract retry", json_mode=json_mode, fn=_exec)


@extract_app.command("cancel")
def cmd_extract_cancel(
    ctx: typer.Context,
    job_id: str = typer.Argument(..., help="Job ID to cancel."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Cancel a queued, running, or pending_merge extraction job."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        res = cancel_job(ws, job_id)
        return res, f"Job {res['job_id']} status={res['status']}."

    _run_command(command_name="extract cancel", json_mode=json_mode, fn=_exec)


@extract_app.command("worker")
def cmd_extract_worker(
    ctx: typer.Context,
    workers: int = typer.Option(1, "--workers", "-w", min=1, help="Initial worker count in TUI mode."),
    tui: bool | None = typer.Option(None, "--tui/--no-tui", help="Launch interactive TUI for scaling and monitoring workers."),
    server: str | None = typer.Option(None, "--server", help="Remote kb-cli web server IP or URL (e.g. 192.168.1.10:8765)."),
    worker_id: str | None = typer.Option(None, "--worker-id", hidden=True, help="Explicit worker ID."),
    group_id: str | None = typer.Option(None, "--group-id", hidden=True, help="Worker group ID."),
    once: bool = typer.Option(False, "--once", help="Process available queued jobs and exit."),
    max_jobs: int | None = typer.Option(None, "--max-jobs", help="Maximum jobs to process before exiting."),
    poll_interval: float = typer.Option(1.0, "--poll-interval", help="Polling interval in seconds."),
    lease_sec: int = typer.Option(120, "--lease-sec", help="Lease duration in seconds."),
    pi_bin: str | None = typer.Option(None, "--pi-bin", help="Override Pi CLI binary path."),
    token: str | None = typer.Option(
        None,
        "--token",
        envvar="KB_CLI_WEB_TOKEN",
        help="Access token for --server mode (must match the web server's KB_CLI_WEB_TOKEN).",
    ),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Run extraction job worker (interactive TUI by default in TTY unless --once/--json)."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)
    use_tui = (
        not once
        and max_jobs is None
        and not json_mode
        and worker_id is None
        and (tui is True or (tui is None and sys.stdin.isatty() and sys.stdout.isatty()))
    )

    def _exec() -> tuple[dict[str, Any], str]:
        server_url = normalize_server_url(server) if server else None
        ws = None if server_url else require_workspace(root)
        if use_tui:
            res = run_worker_tui(
                ws,
                server_url=server_url,
                initial_workers=workers,
                poll_interval=poll_interval,
                lease_sec=lease_sec,
                pi_bin=pi_bin,
                auth_token=token,
            )
            return res, "Worker TUI exited."
        if server_url:
            res = run_remote_worker(
                server_url,
                worker_id=worker_id,
                group_id=group_id,
                once=once,
                max_jobs=max_jobs,
                poll_interval=poll_interval,
                lease_sec=lease_sec,
                pi_bin=pi_bin,
                log_fn=(None if json_mode else typer.echo),
                auth_token=token,
            )
            return res, f"Remote worker {res['worker_id']} processed {res['processed_count']} job(s)."
        assert ws is not None
        res = run_worker(
            ws,
            worker_id=worker_id,
            group_id=group_id,
            once=once,
            max_jobs=max_jobs,
            poll_interval=poll_interval,
            lease_sec=lease_sec,
            pi_bin=pi_bin,
            log_fn=(None if json_mode else typer.echo),
        )
        return res, f"Worker {res['worker_id']} processed {res['processed_count']} job(s)."

    _run_command(command_name="extract worker", json_mode=json_mode, fn=_exec)


def _split_csv(val: str | None) -> list[str] | None:
    if not val:
        return None
    parts = [p.strip() for p in val.split(",") if p.strip()]
    return parts or None


def _run_read_query(
    *,
    command_name: str,
    json_mode: bool,
    root: Path,
    fn: Callable[[Path], tuple[dict[str, Any], str]],
) -> None:
    """Run a read-only query under LOCK_SH, reporting degraded sources."""
    gen_id: int | None = None
    degraded: list[dict[str, Any]] = []
    try:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=False):
            degraded = compute_degraded_sources(ws)
            data, human_text = fn(ws)
        if isinstance(data, dict):
            gen_id = data.get("generation_id")
        emit_response(
            json_mode=json_mode,
            command=command_name,
            ok=True,
            generation_id=gen_id,
            degraded_sources=degraded,
            data=data,
            human_text=human_text,
        )
    except KBError as exc:
        emit_response(
            json_mode=json_mode,
            command=command_name,
            ok=False,
            generation_id=gen_id,
            degraded_sources=degraded,
            data=exc.details or {},
            errors=[exc.to_dict()],
            exit_code=exc.exit_code,
        )


@tags_app.command("list")
def cmd_tags_list(
    ctx: typer.Context,
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """List configured tag namespaces, controlled values, aliases, and presets."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec(ws: Path) -> tuple[dict[str, Any], str]:
        data = list_tag_catalog(ws)
        lines = [
            f"- {ns['namespace']} ({ns.get('tier') or 'semi'}): {len(ns['values'])} value(s)"
            for ns in data["namespaces"]
        ]
        lines += [f"- preset {p['name']}: {', '.join(p['tags']) or '-'}" for p in data["presets"]]
        return data, "\n".join(lines) if lines else "No tag taxonomy configured."

    _run_read_query(command_name="tags list", json_mode=json_mode, root=root, fn=_exec)


@tags_app.command("facets")
def cmd_tags_facets(
    ctx: typer.Context,
    category: str | None = typer.Option(None, "--category", help="Comma-separated category filter."),
    scenario: str | None = typer.Option(None, "--scenario", help="Comma-separated scenario filter."),
    status: str | None = typer.Option(None, "--status", help="Status filter."),
    preset: str | None = typer.Option(None, "--preset", help="Perspective preset (req / dev / test / ops)."),
    tags: str | None = typer.Option(None, "--tags", help="Comma-separated tag filter."),
    tag_mode: str | None = typer.Option(None, "--tag-mode", help="all|any (default from kb-cli.yaml)."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Report document and symbol tag counts grouped by namespace."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec(ws: Path) -> tuple[dict[str, Any], str]:
        data = tag_facets(
            ws,
            categories=_split_csv(category),
            scenarios=_split_csv(scenario),
            status=status,
            preset=preset,
            tags=_split_csv(tags),
            tag_mode=tag_mode,
        )
        if not data.get("index_ready"):
            return data, "Index not ready. Run 'kb-cli index' first."
        lines = [
            f"- {item['tag']} docs={item['documents']} symbols={item['symbols']}"
            for ns_items in data["namespaces"].values()
            for item in ns_items
        ]
        return data, "\n".join(lines) if lines else "No tags indexed."

    _run_read_query(command_name="tags facets", json_mode=json_mode, root=root, fn=_exec)


@tags_app.command("retag")
def cmd_tags_retag(
    ctx: typer.Context,
    doc_id: str | None = typer.Option(None, "--doc", help="Retag a specific doc_id."),
    force: bool = typer.Option(False, "--force", help="Retag documents with lock_human_edits enabled."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Re-evaluate deterministic rule tags on kb/docs/ without requiring staging."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)

    def _exec() -> tuple[dict[str, Any], str]:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=True):
            res = retag_docs(ws, doc_id=doc_id, force=force)
        text = (
            f"Retagged {len(res['retagged'])} doc(s), unchanged={len(res['unchanged'])}, "
            f"skipped_locked={len(res['skipped_locked'])}"
        )
        return res, text

    _run_command(command_name="tags retag", json_mode=json_mode, fn=_exec)


@app.command("browse")
def cmd_browse(
    ctx: typer.Context,
    category: str | None = typer.Option(None, "--category", help="Comma-separated category filter."),
    scenario: str | None = typer.Option(None, "--scenario", help="Comma-separated scenario filter."),
    tags: str | None = typer.Option(None, "--tags", help="Comma-separated tags filter (alias-normalized)."),
    tag_mode: str | None = typer.Option(None, "--tag-mode", help="Tag combination mode: all|any (default from kb-cli.yaml)."),
    exclude_tags: str | None = typer.Option(None, "--exclude-tags", help="Comma-separated tags to exclude."),
    preset: str | None = typer.Option(None, "--preset", help="Perspective preset (req / dev / test / ops)."),
    include_symbols: bool = typer.Option(False, "--include-symbols", help="Include matching code symbols."),
    owner: str | None = typer.Option(None, "--owner", help="Owner filter."),
    status: str | None = typer.Option(None, "--status", help="Status filter."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Browse knowledge metadata and tags from index.sqlite."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)
    gen_id: int | None = None
    degraded: list[dict[str, Any]] = []

    def _exec() -> tuple[dict[str, Any], str]:
        nonlocal gen_id, degraded
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=False):
            degraded = compute_degraded_sources(ws)
            data, gen_id = browse_docs(
                ws,
                categories=_split_csv(category),
                scenarios=_split_csv(scenario),
                tags=_split_csv(tags),
                tag_mode=tag_mode,
                exclude_tags=_split_csv(exclude_tags),
                preset=preset,
                include_symbols=include_symbols,
                owner=owner,
                status=status,
            )
        lines = [f"- {d['doc_id']} [{d['category']}/{d['scenario']}] {d['title']}" for d in data["docs"]]
        return data, "\n".join(lines) if lines else "No matching documents."

    try:
        data, human_text = _exec()
        emit_response(
            json_mode=json_mode,
            command="browse",
            ok=True,
            generation_id=gen_id,
            degraded_sources=degraded,
            data=data,
            human_text=human_text,
        )
    except KBError as exc:
        emit_response(
            json_mode=json_mode,
            command="browse",
            ok=False,
            generation_id=gen_id,
            degraded_sources=degraded,
            data=exc.details or {},
            errors=[exc.to_dict()],
            exit_code=exc.exit_code,
        )


@app.command("search")
def cmd_search(
    ctx: typer.Context,
    query: str = typer.Argument(..., help="Search query or regex."),
    category: str | None = typer.Option(None, "--category", help="Comma-separated category filter."),
    scenario: str | None = typer.Option(None, "--scenario", help="Comma-separated scenario filter."),
    tags: str | None = typer.Option(None, "--tags", help="Comma-separated tags filter (alias-normalized)."),
    tag_mode: str | None = typer.Option(None, "--tag-mode", help="Tag combination mode: all|any (default from kb-cli.yaml)."),
    exclude_tags: str | None = typer.Option(None, "--exclude-tags", help="Comma-separated tags to exclude."),
    preset: str | None = typer.Option(None, "--preset", help="Perspective preset (req / dev / test / ops)."),
    include_symbols: bool = typer.Option(False, "--include-symbols", help="Include matching code symbols."),
    entity: str | None = typer.Option(None, "--entity", help="Entity filter."),
    related_to: str | None = typer.Option(None, "--related-to", help="Filter to docs related to doc_id."),
    related_types: str | None = typer.Option(None, "--related-type", help="Filter related docs by relationship type."),
    related_origins: str | None = typer.Option(None, "--related-origin", help="Comma-separated evidence origins: metadata|markdown|ast|extraction|metadata_entity (editorial is an alias of metadata)."),
    relation_direction: str = typer.Option("both", "--relation-direction", help="in|out|both"),
    status: str | None = typer.Option(None, "--status", help="Status filter."),
    top_k: int = typer.Option(10, "--top-k", help="Max hits to return."),
    regex: bool = typer.Option(False, "--regex", help="Treat query as regular expression."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Narrow candidates via SQLite and execute targeted ripgrep (rg) on doc.md files."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)
    gen_id: int | None = None
    degraded: list[dict[str, Any]] = []

    try:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=False):
            degraded = compute_degraded_sources(ws)
            data, gen_id = search_docs(
                ws,
                query=query,
                categories=_split_csv(category),
                scenarios=_split_csv(scenario),
                tags=_split_csv(tags),
                tag_mode=tag_mode,
                exclude_tags=_split_csv(exclude_tags),
                preset=preset,
                include_symbols=include_symbols,
                entity=entity,
                related_to=related_to,
                relation_types=_split_csv(related_types),
                relation_origins=_split_csv(related_origins),
                relation_direction=relation_direction,
                status=status,
                top_k=top_k,
                regex=regex,
            )
        lines = [f"- {h['doc_id']} [{h.get('file', 'doc.md')}] ({h['heading']} L{h['matched_lines']}): {h['title']}" for h in data["hits"]]
        emit_response(
            json_mode=json_mode,
            command="search",
            ok=True,
            generation_id=gen_id,
            degraded_sources=degraded,
            data=data,
            human_text="\n".join(lines) if lines else "No hits found.",
        )
    except KBError as exc:
        emit_response(
            json_mode=json_mode,
            command="search",
            ok=False,
            generation_id=gen_id,
            degraded_sources=degraded,
            data=exc.details or {},
            errors=[exc.to_dict()],
            exit_code=exc.exit_code,
        )


@app.command("fetch")
def cmd_fetch(
    ctx: typer.Context,
    doc_id: str = typer.Argument(..., help="Document ID to fetch."),
    file: str = typer.Option("doc.md", "--file", help="Target file: doc.md or extraction.md."),
    section: str | None = typer.Option(None, "--section", help="Section anchor or heading."),
    lines: str | None = typer.Option(None, "--lines", help="Line range A-B."),
    revision: int | None = typer.Option(None, "--revision", help="Expected revision for optimistic check."),
    with_meta: bool = typer.Option(False, "--with-meta", help="Include full doc.meta.json."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Fetch exact section or line range from doc.md under shared LOCK_SH."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)
    gen_id: int | None = None
    degraded: list[dict[str, Any]] = []

    try:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=False):
            degraded = compute_degraded_sources(ws)
            data, gen_id = fetch_doc(
                ws,
                doc_id=doc_id,
                file=file,
                section=section,
                lines=lines,
                revision=revision,
                with_meta=with_meta,
            )
        emit_response(
            json_mode=json_mode,
            command="fetch",
            ok=True,
            generation_id=gen_id,
            degraded_sources=degraded,
            data=data,
            human_text=data["content"],
        )
    except KBError as exc:
        emit_response(
            json_mode=json_mode,
            command="fetch",
            ok=False,
            generation_id=gen_id,
            degraded_sources=degraded,
            data=exc.details or {},
            errors=[exc.to_dict()],
            exit_code=exc.exit_code,
        )


@app.command("expand")
def cmd_expand(
    ctx: typer.Context,
    doc_id: str = typer.Argument(..., help="Document ID to expand."),
    depth: int = typer.Option(1, "--depth", help="Traversal depth."),
    direction: str = typer.Option("both", "--direction", help="both|out|in"),
    include_rejected: bool = typer.Option(False, "--include-rejected", help="Include relationships that were rejected."),
    include_entity_candidates: bool = typer.Option(False, "--include-entity-candidates", help="Include shared-entity candidates."),
    include_deprecated: bool = typer.Option(False, "--include-deprecated", help="Include deprecated documents (diagnostic override)."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Expand explicit relations and optional shared-entity candidates."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)
    gen_id: int | None = None
    degraded: list[dict[str, Any]] = []

    try:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=False):
            degraded = compute_degraded_sources(ws)
            data, gen_id = expand_doc(
                ws,
                doc_id=doc_id,
                depth=depth,
                direction=direction,
                include_rejected=include_rejected,
                include_entity_candidates=include_entity_candidates,
                include_deprecated=include_deprecated,
            )
        text = f"Explicit relations: {len(data['explicit_relations'])}, Entity candidates: {len(data['shared_entity_candidates'])}"
        emit_response(
            json_mode=json_mode,
            command="expand",
            ok=True,
            generation_id=gen_id,
            degraded_sources=degraded,
            data=data,
            human_text=text,
        )
    except KBError as exc:
        emit_response(
            json_mode=json_mode,
            command="expand",
            ok=False,
            generation_id=gen_id,
            degraded_sources=degraded,
            data=exc.details or {},
            errors=[exc.to_dict()],
            exit_code=exc.exit_code,
        )


@app.command("ast")
def cmd_ast(
    ctx: typer.Context,
    query: str = typer.Argument(..., help="Symbol, table, or config key query."),
    mode: str = typer.Option("symbol", "--mode", help="symbol|callers|callees|refs|tables|config"),
    repo: str | None = typer.Option(None, "--repo", help="Filter by repo_id."),
    lang: str | None = typer.Option(None, "--lang", help="Filter by language: java|sql|shell|plsql"),
    depth: int = typer.Option(2, "--depth", help="Traversal depth."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Query structured AST symbols and edges."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)
    gen_id: int | None = None
    degraded: list[dict[str, Any]] = []

    try:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=False):
            degraded = compute_degraded_sources(ws)
            data, gen_id = query_ast(
                ws,
                query=query,
                mode=mode,
                repo_id=repo,
                lang=lang,
                depth=depth,
            )
        text = f"AST [{mode}]: {len(data['symbols'])} symbol(s), {len(data['edges'])} edge(s)"
        emit_response(
            json_mode=json_mode,
            command="ast",
            ok=True,
            generation_id=gen_id,
            degraded_sources=degraded,
            data=data,
            human_text=text,
        )
    except KBError as exc:
        emit_response(
            json_mode=json_mode,
            command="ast",
            ok=False,
            generation_id=gen_id,
            degraded_sources=degraded,
            data=exc.details or {},
            errors=[exc.to_dict()],
            exit_code=exc.exit_code,
        )


@app.command("graph")
def cmd_graph(
    ctx: typer.Context,
    node_id: str = typer.Argument(..., help="Stable knowledge node ID, such as doc:<doc_id> or sym:<symbol_id>."),
    direction: str = typer.Option("both", "--direction", help="out|in|both"),
    edge_types: str | None = typer.Option(None, "--type", help="Comma-separated relationship types."),
    origins: str | None = typer.Option(None, "--origin", help="Comma-separated evidence origins: metadata|markdown|ast|extraction|metadata_entity (editorial is an alias of metadata)."),
    depth: int = typer.Option(0, "--depth", min=0, max=6, help="Use a bounded path traversal when greater than zero."),
    budget: int = typer.Option(500, "--budget", min=1, max=5000, help="Maximum number of returned paths (reaching it sets truncated)."),
    actor_id: str | None = typer.Option(None, "--actor", help="Filter relationships reviewed by this actor ID."),
    since: str | None = typer.Option(None, "--since", help="Filter evidence updated at or after this ISO 8601 time (a value without an offset is read as UTC)."),
    until: str | None = typer.Option(None, "--until", help="Filter evidence updated at or before this ISO 8601 time (a value without an offset is read as UTC)."),
    effective_state: str = typer.Option("active", "--effective-state", help="active|rejected|needs_review|any"),
    include_unresolved: bool = typer.Option(False, "--include-unresolved", help="Include pending unresolved references."),
    include_deprecated: bool = typer.Option(False, "--include-deprecated", help="Include deprecated documents (diagnostic override)."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    json_opt: bool = typer.Option(False, "--json", help="Output structured JSON envelope."),
) -> None:
    """Query typed knowledge relationships and evidence paths."""
    root, json_mode = _resolve_ctx(ctx, root_opt, json_opt)
    gen_id: int | None = None
    degraded: list[dict[str, Any]] = []
    warnings: list[str] = []
    try:
        ws = require_workspace(root)
        with workspace_lock(ws, exclusive=False):
            degraded = compute_degraded_sources(ws)
            # Checked before the mode split: a path query does not read the state and
            # time filters, and an invalid one must not pass silently there either.
            since, until = validate_graph_query(
                direction=direction,
                effective_state=effective_state,
                since=since,
                until=until,
            )
            conn, gen_id = open_index_db(ws, read_only=True, check_rebuild_state=True)
            try:
                if depth:
                    data = query_paths(
                        conn,
                        start_node_id=node_id,
                        predicates=_split_csv(edge_types),
                        origins=_split_csv(origins),
                        direction=direction,
                        max_depth=depth,
                        budget=budget,
                        include_deprecated=include_deprecated,
                    )
                else:
                    data = query_edges(
                        conn,
                        node_id=node_id,
                        direction=direction,
                        predicates=_split_csv(edge_types),
                        origins=_split_csv(origins),
                        actor_id=actor_id,
                        since=since,
                        until=until,
                        effective_state=effective_state,
                        include_deprecated=include_deprecated,
                    )
                data["degraded_sources"] = degraded
                if include_unresolved:
                    data["unresolved_references"] = get_unresolved_references(conn)
                review_warning = edge_reviews_warning(conn)
                if review_warning:
                    warnings.append(review_warning)
            finally:
                conn.close()
        count = len(data.get("paths", data.get("edges", [])))
        emit_response(json_mode=json_mode, command="graph", ok=True, generation_id=gen_id, degraded_sources=degraded, data=data, warnings=warnings, human_text=f"Knowledge graph: {count} result(s)")
    except KBError as exc:
        emit_response(json_mode=json_mode, command="graph", ok=False, generation_id=gen_id, degraded_sources=degraded, data=exc.details or {}, errors=[exc.to_dict()], exit_code=exc.exit_code)


@app.command("mcp")
def cmd_mcp(
    ctx: typer.Context,
    from_cwd: bool = typer.Option(False, "--from-cwd", help="Bind to the Agent's working directory at startup."),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Write debug logs to stderr and the workspace log file."),
) -> None:
    """Serve read-only workspace queries over MCP stdio."""
    root, _ = _resolve_ctx(ctx, None, False)
    try:
        ws = Path.cwd().resolve() if from_cwd else require_workspace(root)
        setup_logging(ws, verbose=_verbose(ctx, verbose))
        try:
            from kb_cli.mcp_server import serve_mcp
        except ModuleNotFoundError as exc:
            if exc.name != "mcp":
                raise
            raise KBError("MCP_NOT_INSTALLED", "Install the MCP extra with pip install 'kb-cli[mcp]'.") from exc
        serve_mcp(ws, app)
    except KBError as exc:
        emit_response(
            json_mode=False,
            command="mcp",
            ok=False,
            errors=[exc.to_dict()],
            exit_code=exc.exit_code,
        )


@app.command("web")
def cmd_web(
    ctx: typer.Context,
    host: str = typer.Option("127.0.0.1", "--host", help="Host address to bind (default 127.0.0.1; use 0.0.0.0 to accept remote workers)."),
    port: int | None = typer.Option(None, "--port", help="Port to bind (defaults to kb-cli.yaml web.port or 8765)."),
    token: str | None = typer.Option(
        None,
        "--token",
        envvar="KB_CLI_WEB_TOKEN",
        help="Shared access token. Required when binding a non-loopback host.",
    ),
    open_browser: bool = typer.Option(False, "--open", help="Open the local Web UI in the default browser."),
    root_opt: Path | None = typer.Option(None, "--root", help="Workspace root directory."),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Write debug logs to stderr and the workspace log file."),
) -> None:
    """Start the FastAPI Web management UI (loopback 127.0.0.1 by default)."""
    import logging
    import threading
    import webbrowser
    import uvicorn

    from kb_cli.core.config import load_config
    from kb_cli.web.app import create_app

    root, _ = _resolve_ctx(ctx, root_opt, False)
    try:
        ws = require_workspace(root)
        auth_token = (token or "").strip()
        loopback_hosts = {"127.0.0.1", "localhost", "::1"}
        if host not in loopback_hosts and not auth_token:
            raise KBError(
                code="AUTH_TOKEN_REQUIRED",
                message=(
                    f"Refusing to bind {host} without an access token. "
                    "Set KB_CLI_WEB_TOKEN or pass --token; remote workers must use the same value."
                ),
                exit_code=2,
            )
    except KBError as exc:
        typer.echo(f"Error: {exc.message}", err=True)
        raise typer.Exit(code=exc.exit_code)

    cfg = load_config(ws)
    target_port = int(port if port is not None else (cfg.get("web") or {}).get("port", 8765))
    browser_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    url = f"http://{browser_host}:{target_port}"

    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    typer.echo(f"Starting kb-cli Web UI at http://{host}:{target_port} (workspace: {ws})")
    debug = _verbose(ctx, verbose)
    log_path = setup_logging(ws, verbose=debug)
    if log_path is not None:
        typer.echo(f"Logs: {log_path}")
    if auth_token:
        typer.echo("Access token is required for /api; remote workers must send the same KB_CLI_WEB_TOKEN.")
    log = logging.getLogger("kb_cli.web")
    log.info("Starting web server host=%s port=%s workspace=%s", host, target_port, ws)

    try:
        uvicorn.run(
            create_app(ws, auth_token=auth_token or None),
            host=host,
            port=target_port,
            log_level="debug" if debug else "info",
            # Keep uvicorn's records on the handlers installed above, so startup and
            # shutdown lines (and any traceback) also reach the workspace log file.
            log_config=None,
        )
    finally:
        log.info("Web server stopped")


if __name__ == "__main__":
    app()
