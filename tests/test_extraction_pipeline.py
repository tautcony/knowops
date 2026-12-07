"""Tests for extraction profiles, queue lifecycle, Pi/ACP adapters, candidate validation, and merge."""

from __future__ import annotations

import json
import sqlite3
import stat
import threading
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from fastapi.testclient import TestClient

from kb_cli.cli import app
from kb_cli.core.config import init_workspace
from kb_cli.core.doc_utils import utc_now_iso
from kb_cli.core.extraction.queue import append_job_event, extraction_job_dir, open_jobs_db
from kb_cli.core.pipeline.runner import run_pipeline
from kb_cli.core.pipeline.sources import add_source
from kb_cli.web.app import create_app
from kb_cli.core.extraction.agent_adapter import AgentExecutionError, run_pi_cli_agent
from kb_cli.core.extraction.profiles import resolve_profile
from kb_cli.core.extraction.queue import (
    claim_next_job,
    get_job_status,
    jobs_db_path,
    renew_lease,
    submit_job,
)
from kb_cli.core.extraction.state import compute_llm_processing_state
from kb_cli.core.extraction.validator import validate_candidate
from kb_cli.core.extraction.worker import run_worker

runner = CliRunner()


def _invoke_json(ws: Path, args: list[str], expect_exit: int = 0) -> dict:
    res = runner.invoke(app, ["--root", str(ws), *args, "--json"])
    assert res.exit_code == expect_exit, f"cmd={args} exit={res.exit_code} out={res.output}"
    return json.loads(res.output)



def _write_mock_pi_script(path: Path, mode: str = "success") -> Path:
    if mode == "success":
        code = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
cwd = Path.cwd()
snap = Path(os.environ["KB_EXTRACT_SNAPSHOT_DIR"])
primary = (snap / "inputs" / "primary.md").read_text(encoding="utf-8").splitlines()
quote = primary[0] if primary else "empty"
cand = {
    "schema_version": "1.0",
    "items": [
        {
            "kind": "fact",
            "title": "Primary Rule",
            "content": f"Extracted from primary: {quote}",
            "evidences": [{"input_id": "primary", "start_line": 1, "end_line": 1, "quote": quote}],
        }
    ],
}
print(json.dumps({"type": "agent_start", "cwd": str(cwd), "argv": sys.argv[1:]}), flush=True)
print(json.dumps({"type": "result", "candidate": cand}), flush=True)
"""
    elif mode == "transient_then_ok":
        code = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
snap = Path(os.environ["KB_EXTRACT_SNAPSHOT_DIR"])
marker = snap / ".attempt_marker"
if not marker.exists():
    marker.write_text("1", encoding="utf-8")
    sys.stderr.write("temporary rate limit error")
    sys.exit(75)
primary = (snap / "inputs" / "primary.md").read_text(encoding="utf-8").splitlines()
quote = primary[0] if primary else "empty"
cand = {
    "schema_version": "1.0",
    "items": [
        {
            "kind": "fact",
            "title": "Recovered Rule",
            "content": "Recovered on retry",
            "evidences": [{"input_id": "primary", "start_line": 1, "end_line": 1, "quote": quote}],
        }
    ],
}
print(json.dumps({"type": "result", "candidate": cand}), flush=True)
"""
    elif mode == "sleep":
        code = """#!/usr/bin/env python3
import subprocess, time
subprocess.Popen(["sleep", "30"])
time.sleep(30)
"""
    else:
        code = """#!/usr/bin/env python3
import json
print(json.dumps({"type": "result", "candidate": {"schema_version": "1.0", "items": [{"kind": "fact", "title": "Bad", "content": "No evidence", "evidences": []}]}}))
"""
    path.write_text(code, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path



def _setup_workspace_with_profile(ws: Path, *, bind_scenario: str | None = None) -> None:
    _invoke_json(ws, ["init"])
    cfg = yaml.safe_load((ws / "kb-cli.yaml").read_text(encoding="utf-8"))
    cfg["extraction"] = {
        "max_concurrent_jobs": 1,
        "profiles": {
            "project-knowledge": {
                "agent": "pi",
                "model": "openai/gpt-4o-mini",
                "startup_prompt": "Extract business rules and evidence.",
                "skills": ["extract-project-knowledge", "verify-source-evidence"],
                "timeout_sec": 30,
                "max_attempts": 2,
            },
            "alt-knowledge": {
                "agent": "pi",
                "model": "openai/gpt-4o",
                "prompt": "Alternative prompt.",
                "skills": ["extract-project-knowledge"],
                "timeout_sec": 30,
                "max_attempts": 2,
            },
        },
    }
    (ws / "kb-cli.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    if bind_scenario:
        tax = yaml.safe_load((ws / "rules" / "taxonomy.yaml").read_text(encoding="utf-8"))
        tax["categories"]["product_doc"]["scenarios"][bind_scenario]["extraction_profile"] = "project-knowledge"
        (ws / "rules" / "taxonomy.yaml").write_text(yaml.safe_dump(tax, allow_unicode=True), encoding="utf-8")



def test_task_2_1_profiles_taxonomy_binding_and_skills(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _setup_workspace_with_profile(ws, bind_scenario="requirement_spec")

    # Bound scenario resolves project-knowledge
    p_bound = resolve_profile(ws, category="product_doc", scenario="requirement_spec")
    assert p_bound is not None
    assert p_bound.profile_id == "project-knowledge"
    assert p_bound.profile_version.startswith("sha256:")

    # Explicit overrides binding
    p_exp = resolve_profile(ws, category="product_doc", scenario="requirement_spec", explicit_profile="alt-knowledge")
    assert p_exp is not None
    assert p_exp.profile_id == "alt-knowledge"

    # Unbound scenario returns None
    p_none = resolve_profile(ws, category="product_doc", scenario="tech_design")
    assert p_none is None

    # Modifying workspace skill file changes profile_version
    ws_skill = ws / "skills" / "extraction" / "extract-project-knowledge"
    ws_skill.mkdir(parents=True)
    (ws_skill / "SKILL.md").write_text("---\nname: extract-project-knowledge\ndescription: custom\n---\n# Custom\n", encoding="utf-8")
    p_changed = resolve_profile(ws, category="product_doc", scenario="requirement_spec")
    assert p_changed is not None
    assert p_changed.profile_version != p_bound.profile_version

    # Built-in verify-source-evidence skill includes scripts/verify_candidate.py and runs standalone
    import subprocess
    import sys

    from kb_cli.core.extraction.profiles import snapshot_profile_to_dir
    snap = tmp_path / "snap"
    (snap / "inputs").mkdir(parents=True)
    (snap / "inputs" / "primary.md").write_text("Line 1\nRule A applies\nLine 3\n", encoding="utf-8")
    (snap / "inputs" / "manifest.json").write_text(
        json.dumps({"inputs": [{"input_id": "primary", "file": "inputs/primary.md"}]}),
        encoding="utf-8",
    )
    snapshot_profile_to_dir(p_bound, snap)
    script = snap / ".agents" / "skills" / "verify-source-evidence" / "scripts" / "verify_candidate.py"
    assert script.is_file()
    cand_file = snap / "candidate.json"
    cand_file.write_text(
        json.dumps({
            "schema_version": "1.0",
            "items": [{"kind": "fact", "title": "Rule A", "content": "Rule A applies", "evidences": [{"input_id": "primary", "start_line": 2, "end_line": 2, "quote": "WRONG"}]}],
        }),
        encoding="utf-8",
    )
    assert subprocess.run([sys.executable, str(script), "candidate.json"], cwd=str(snap)).returncode == 1
    assert subprocess.run([sys.executable, str(script), "candidate.json", "--fix-quotes"], cwd=str(snap)).returncode == 0
    assert subprocess.run([sys.executable, str(script), "candidate.json"], cwd=str(snap)).returncode == 0



def test_task_2_2_queue_uniqueness_lease_retry_cancel(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _setup_workspace_with_profile(ws, bind_scenario="requirement_spec")
    f = tmp_path / "doc1.md"
    f.write_text("# Expense Policy\n\nReceipts over 500 require manager approval.\n", encoding="utf-8")
    _invoke_json(ws, ["ingest", "--path", str(f), "--type", "product_doc/requirement_spec", "--doc", "doc-expense-001"])
    _invoke_json(ws, ["normalize", "--doc", "doc-expense-001"])
    _invoke_json(ws, ["meta", "--doc", "doc-expense-001"])

    # Concurrent submissions must result in a single active job
    results: list[dict] = []
    errors: list[Exception] = []

    def _submit() -> None:
        try:
            results.append(submit_job(ws, doc_id="doc-expense-001"))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_submit) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    job_ids = {r["job_id"] for r in results}
    assert len(job_ids) == 1
    jid = next(iter(job_ids))

    # Lease claim, renew, and expired-lease reclaim on restart
    claimed = claim_next_job(ws, worker_id="w1", lease_sec=60)
    assert claimed is not None and claimed["job_id"] == jid
    assert renew_lease(ws, job_id=jid, lease_token=claimed["lease_token"], lease_sec=60)

    # Simulate crashed worker by backdating lease_expires_at
    conn = sqlite3.connect(str(jobs_db_path(ws)))
    conn.execute("UPDATE extraction_jobs SET lease_expires_at = '2020-01-01T00:00:00Z' WHERE job_id = ?", (jid,))
    conn.commit()
    conn.close()

    reclaimed = claim_next_job(ws, worker_id="w2", lease_sec=60)
    assert reclaimed is not None and reclaimed["job_id"] == jid
    assert reclaimed["attempt"] == 2

    # Cancel and verify list/status CLI
    canc = _invoke_json(ws, ["extract", "cancel", jid])
    assert canc["data"]["status"] == "cancelled"
    listed = _invoke_json(ws, ["extract", "list", "--doc", "doc-expense-001"])
    assert len(listed["data"]["jobs"]) == 1
    st = _invoke_json(ws, ["extract", "status", jid])
    assert st["data"]["status"] == "cancelled"



def test_task_2_3_pi_adapter_mock_and_timeout_kill(tmp_path: Path) -> None:
    snap = tmp_path / "snap"
    (snap / "inputs").mkdir(parents=True)
    (snap / "inputs" / "primary.md").write_text("# Doc\nLine 2\n", encoding="utf-8")
    (snap / "inputs" / "manifest.json").write_text(json.dumps({"inputs": [{"file": "inputs/primary.md"}]}), encoding="utf-8")
    skill_md = snap / "SKILL.md"
    skill_md.write_text("# Skill\n", encoding="utf-8")

    mock_pi = _write_mock_pi_script(tmp_path / "mock_pi.py", mode="success")
    res = run_pi_cli_agent(
        snapshot_dir=snap,
        model="openai/gpt-4o-mini",
        prompt="Extract",
        skill_files=[skill_md],
        timeout_sec=10,
        agent_bin=str(mock_pi),
    )
    assert res.candidate["items"][0]["kind"] == "fact"
    assert any(ev.get("type") == "agent_start" for ev in res.events)

    sleep_pi = _write_mock_pi_script(tmp_path / "sleep_pi.py", mode="sleep")
    with pytest.raises(AgentExecutionError) as exc_info:
        run_pi_cli_agent(
            snapshot_dir=snap,
            model="openai/gpt-4o-mini",
            prompt="Extract",
            skill_files=[skill_md],
            timeout_sec=1,
            agent_bin=str(sleep_pi),
        )
    assert exc_info.value.code == "AGENT_TIMEOUT"
    assert exc_info.value.transient is True



def test_task_3_1_validator_and_state_machine(tmp_path: Path) -> None:
    inputs_map = {"primary": ["# Title", "Rule: timeout is 30s.", "End."]}
    assert validate_candidate(
        {
            "schema_version": "1.0",
            "items": [
                {
                    "kind": "fact",
                    "title": "Timeout",
                    "content": "Timeout is 30s",
                    "evidences": [{"input_id": "primary", "start_line": 2, "end_line": 2, "quote": "timeout is 30s"}],
                }
            ],
        },
        inputs_map,
    ) == []

    # Invalid line range / missing evidence / secret leak
    errs = validate_candidate(
        {
            "schema_version": "1.0",
            "items": [
                {"kind": "fact", "title": "NoEv", "content": "password=Leak12345!", "evidences": []},
                {
                    "kind": "conflict",
                    "title": "BadLine",
                    "content": "Bad",
                    "evidences": [{"input_id": "primary", "start_line": 99, "end_line": 100, "quote": "nope"}],
                },
            ],
        },
        inputs_map,
    )
    assert len(errs) >= 3



def test_task_3_2_pipeline_with_llm_merge_job_stale_and_superseded(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _setup_workspace_with_profile(ws, bind_scenario="requirement_spec")
    src_dir = ws / "kb" / "sources" / "files" / "reqs"
    src_dir.mkdir(parents=True)
    req_file = src_dir / "reimbursement.md"
    req_file.write_text("# Reimbursement\n\nApproval threshold is 500 RMB.\n", encoding="utf-8")

    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "reqs",
                "source_type": "local_dir",
                "path": "kb/sources/files/reqs",
                "path_mappings": [{"glob": "**/*", "category": "product_doc", "scenario": "requirement_spec"}],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg), encoding="utf-8")

    # 1. pipeline run --with-llm auto-enqueues job
    p1 = _invoke_json(ws, ["pipeline", "run", "--all", "--with-llm"])
    assert p1["data"]["extraction"]["submitted"] == 1
    jid1 = p1["data"]["extraction"]["results"][0]["job_id"]
    did = p1["data"]["extraction"]["results"][0]["doc_id"]

    # 2. Worker executes with transient failure then succeeds on retry
    mock_pi_retry = _write_mock_pi_script(tmp_path / "mock_pi_retry.py", mode="transient_then_ok")
    run_worker(ws, once=True, pi_bin=str(mock_pi_retry))
    st1 = get_job_status(ws, jid1)
    assert st1["status"] == "queued"  # Backoff requeued

    # Make available_at immediate and run worker again
    conn = sqlite3.connect(str(jobs_db_path(ws)))
    conn.execute("UPDATE extraction_jobs SET available_at = '2020-01-01T00:00:00Z' WHERE job_id = ?", (jid1,))
    conn.commit()
    conn.close()

    run_worker(ws, once=True, pi_bin=str(mock_pi_retry))
    st2 = get_job_status(ws, jid1)
    assert st2["status"] == "succeeded"

    doc_dir = ws / "kb" / "docs" / "product_doc" / "requirement_spec" / did
    md_after = (doc_dir / "doc.md").read_text(encoding="utf-8")
    ext_md_after = (doc_dir / "extraction.md").read_text(encoding="utf-8")
    ext_json_after = json.loads((doc_dir / "extraction.json").read_text(encoding="utf-8"))
    meta_after = json.loads((doc_dir / "doc.meta.json").read_text(encoding="utf-8"))
    assert "<!-- kb-cli:extraction:start -->" not in md_after
    assert "## Agent 知识提炼" in ext_md_after
    assert len(ext_json_after["items"]) >= 1
    assert compute_llm_processing_state(meta_after, md_after, doc_dir=doc_dir) == "current"

    # 3. Upstream base doc update leaves doc.md pure and sets state to stale
    req_file.write_text("# Reimbursement\n\nApproval threshold is now 1000 RMB.\n", encoding="utf-8")
    _invoke_json(ws, ["pipeline", "run", "--all"])
    md_updated = (doc_dir / "doc.md").read_text(encoding="utf-8")
    meta_updated = json.loads((doc_dir / "doc.meta.json").read_text(encoding="utf-8"))
    assert "<!-- kb-cli:extraction:start -->" not in md_updated
    assert (meta_updated.get("extraction") or {}).get("last_applied") is not None
    assert compute_llm_processing_state(meta_updated, md_updated, doc_dir=doc_dir) == "stale"

    # 4. Human-diverged doc produces pending_merge -> merge --job applies it
    (doc_dir / "doc.md").write_text(md_updated + "\n<!-- human edit -->\n", encoding="utf-8")
    sub_lock = _invoke_json(ws, ["extract", "submit", did])
    jid_lock = sub_lock["data"]["job_id"]
    mock_pi_ok = _write_mock_pi_script(tmp_path / "mock_pi_ok.py", mode="success")
    run_worker(ws, once=True, pi_bin=str(mock_pi_ok))
    assert get_job_status(ws, jid_lock)["status"] == "pending_merge"

    cur_rev = json.loads((doc_dir / "doc.meta.json").read_text(encoding="utf-8"))["governance"]["revision"]
    merged = _invoke_json(ws, ["merge", did, "--job", jid_lock, "--expected-revision", str(cur_rev)])
    assert merged["data"]["status"] == "succeeded"
    assert "<!-- kb-cli:extraction:start -->" not in (doc_dir / "doc.md").read_text(encoding="utf-8")
    assert "## Agent 知识提炼" in (doc_dir / "extraction.md").read_text(encoding="utf-8")

    # 5. Superseded concurrency conflict: modify base doc while job is queued
    (doc_dir / "doc.md").write_text(md_updated, encoding="utf-8")
    sub_sup = _invoke_json(ws, ["extract", "submit", did, "--rerun"])
    jid_sup = sub_sup["data"]["job_id"]
    req_file.write_text("# Reimbursement\n\nApproval threshold changed to 2000 RMB.\n", encoding="utf-8")
    _invoke_json(ws, ["pipeline", "run", "--all"])
    run_worker(ws, once=True, pi_bin=str(mock_pi_ok))
    assert get_job_status(ws, jid_sup)["status"] == "superseded"



def test_pi_list_content_message_update_coalescing_and_acp(tmp_path: Path) -> None:
    from kb_cli.core.extraction.queue import get_job_status, submit_job
    from kb_cli.core.extraction.worker import process_one_job

    ws = tmp_path / "ws"
    _setup_workspace_with_profile(ws, bind_scenario="requirement_spec")
    f = tmp_path / "spec.md"
    f.write_text("# Spec\n\nRule: Always verify signatures.\n", encoding="utf-8")
    _invoke_json(ws, ["ingest", "--path", str(f), "--type", "product_doc/requirement_spec", "--doc", "doc-pi-list"])
    _invoke_json(ws, ["normalize", "--doc", "doc-pi-list"])
    _invoke_json(ws, ["meta", "--doc", "doc-pi-list"])

    # 1. Mock Pi emitting 20 streaming message_update deltas + list content blocks in message_end
    mock_pi = tmp_path / "mock_pi_stream.py"
    mock_pi.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

snap = Path(os.environ["KB_EXTRACT_SNAPSHOT_DIR"])
assert Path.cwd() == snap.parents[2] / "kb"
assert str(snap / "inputs" / "manifest.json") in sys.argv[-1]
assert str(snap / "candidate.json") in sys.argv[-1]
lines = (snap / "inputs" / "primary.md").read_text(encoding="utf-8").splitlines()
quote = next(ln for ln in lines if "Always verify" in ln)
line_no = lines.index(quote) + 1
cand = {
    "schema_version": "1.0",
    "items": [
        {
            "kind": "fact",
            "title": "Signature Rule",
            "content": f"Must verify: {quote}",
            "evidences": [{"input_id": "primary", "start_line": line_no, "end_line": line_no, "quote": quote}],
        }
    ],
}
cand_str = json.dumps(cand, ensure_ascii=False)
print(json.dumps({"type": "tool_execution_start", "toolCallId": "tc-1", "toolName": "read", "args": {"path": "inputs/primary.md"}}), flush=True)
print(json.dumps({"type": "tool_execution_end", "toolCallId": "tc-1", "toolName": "read", "isError": False, "result": {"content": [{"type": "text", "text": quote}]}}), flush=True)
for ch in [cand_str[i:i+5] for i in range(0, 50, 5)]:
    print(json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": ch}}), flush=True)
print(json.dumps({
    "type": "message_end",
    "message": {
        "role": "assistant",
        "content": [
            {"type": "thinking", "thinking": "Extracting signature rule."},
            {"type": "text", "text": cand_str},
        ],
    },
}), flush=True)
""",
        encoding="utf-8",
    )
    mock_pi.chmod(0o755)

    job = submit_job(ws, doc_id="doc-pi-list")
    res = process_one_job(ws, worker_id="w-coalesce", pi_bin=str(mock_pi))
    assert res is not None and res["status"] == "succeeded", res
    st = get_job_status(ws, job["job_id"])
    msg_updates = [ev for ev in st["events"] if ev["event_type"] == "message_update"]
    assert len(msg_updates) == 1
    assert "[Turn 1]" in msg_updates[0]["message"]
    assert "Signature Rule" in msg_updates[0]["message"]
    assert msg_updates[0]["payload"]["turn"] == 1
    assert msg_updates[0]["payload"]["text_chars"] > 0
    tool_calls = [ev for ev in st["events"] if ev["event_type"] == "tool_call"]
    assert len(tool_calls) == 1
    assert "Tool `read`" in tool_calls[0]["message"]
    assert "`done`" in tool_calls[0]["message"]
    assert tool_calls[0]["payload"]["tool_name"] == "read"
    assert tool_calls[0]["payload"]["status"] == "done"
    assert tool_calls[0]["payload"]["args"]["path"] == "inputs/primary.md"

    # 1b. Mock Pi writing out.json file and emitting only a text summary
    mock_pi_file = tmp_path / "mock_pi_outfile.py"
    mock_pi_file.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

snap = Path(os.environ["KB_EXTRACT_SNAPSHOT_DIR"])
assert Path.cwd() == snap.parents[2] / "kb"
prompt = sys.argv[-1]
assert str(snap / "inputs" / "manifest.json") in prompt
assert str(snap / "candidate.json") in prompt
lines = (snap / "inputs" / "primary.md").read_text(encoding="utf-8").splitlines()
quote = next(ln for ln in lines if "Always verify" in ln)
line_no = lines.index(quote) + 1
if "Validation failed" not in prompt:
    quote = "WRONG QUOTE"
cand = {
    "schema_version": "1.0",
    "items": [
        {
            "kind": "fact",
            "title": "Outfile Rule",
            "content": f"Verified from out.json: {quote}",
            "evidences": [{"input_id": "primary", "start_line": line_no, "end_line": line_no, "quote": quote}],
        }
    ],
}
(snap / "out.json").write_text(json.dumps(cand, ensure_ascii=False), encoding="utf-8")
print(json.dumps({"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "Output written to out.json."}]}}), flush=True)
""",
        encoding="utf-8",
    )
    mock_pi_file.chmod(0o755)
    job_out = submit_job(ws, doc_id="doc-pi-list", rerun=True)
    res_out = process_one_job(ws, worker_id="w-outfile", pi_bin=str(mock_pi_file))
    assert res_out is not None and res_out["status"] == "succeeded", res_out
    assert any(ev["event_type"] == "repair_requested" for ev in get_job_status(ws, job_out["job_id"])["events"])

    # 2. Mock ACP JSON-RPC 2.0 agent (initialize -> session/new -> session/update -> session/prompt)
    cfg_path = ws / "kb-cli.yaml"
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg["extraction"]["profiles"]["acp-profile"] = {
        "agent": "acp",
        "model": "acp/default",
        "prompt": "Extract via ACP",
        "skills": ["extract-project-knowledge"],
        "timeout_sec": 30,
        "max_attempts": 1,
    }
    cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")

    mock_acp = tmp_path / "mock_acp.py"
    mock_acp.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

for raw in sys.stdin:
    req = json.loads(raw)
    mid = req["id"]
    method = req["method"]
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}}), flush=True)
    elif method == "session/new":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-1"}}), flush=True)
    elif method == "session/prompt":
        snap = Path(os.environ["KB_EXTRACT_SNAPSHOT_DIR"])
        lines = (snap / "inputs" / "primary.md").read_text(encoding="utf-8").splitlines()
        quote = next(ln for ln in lines if "Always verify" in ln)
        line_no = lines.index(quote) + 1
        cand = {
            "schema_version": "1.0",
            "items": [
                {
                    "kind": "fact",
                    "title": "ACP Extracted Rule",
                    "content": f"ACP: {quote}",
                    "evidences": [{"input_id": "primary", "start_line": line_no, "end_line": line_no, "quote": quote}],
                }
            ],
        }
        txt = json.dumps(cand, ensure_ascii=False)
        # 1. codex-acp format: kind=execute, name=exec_command, _meta.terminal_output_delta
        print(json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "sess-1",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "exec-codex",
                    "name": "exec_command",
                    "kind": "execute",
                    "title": "cat inputs/primary.md",
                    "rawInput": {"command": "cat inputs/primary.md", "cwd": "/tmp"},
                    "status": "in_progress",
                },
            },
        }), flush=True)
        print(json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "sess-1",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "exec-codex",
                    "status": "completed",
                    "_meta": {"terminal_output_delta": {"data": "Rule: Always verify inputs.\\n"}, "terminal_exit": {"exit_code": 0}},
                },
            },
        }), flush=True)
        # 2. dsh format: kind=other, title=bash, content[].content.text
        print(json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "sess-1",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "call_dsh",
                    "kind": "other",
                    "title": "bash",
                    "rawInput": {"command": "ls -la"},
                    "status": "in_progress",
                },
            },
        }), flush=True)
        print(json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "sess-1",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "call_dsh",
                    "status": "completed",
                    "content": [{"type": "content", "content": {"type": "text", "text": "primary.md\\n"}}],
                },
            },
        }), flush=True)
        # 3. pi-acp format: kind=execute, title=command, _meta.terminal_output before completed
        print(json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "sess-1",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "call_pi",
                    "kind": "execute",
                    "title": "pwd",
                    "status": "pending",
                },
            },
        }), flush=True)
        print(json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "sess-1",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "call_pi",
                    "status": "in_progress",
                    "_meta": {"terminal_output": {"data": "/tmp/snap\\n"}},
                },
            },
        }), flush=True)
        print(json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "sess-1",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "call_pi",
                    "status": "completed",
                    "_meta": {"terminal_exit": {"exit_code": 0}},
                },
            },
        }), flush=True)
        for part in (txt[:len(txt)//2], txt[len(txt)//2:]):
            print(json.dumps({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {"sessionId": "sess-1", "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": part}}},
            }), flush=True)
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}}), flush=True)
""",
        encoding="utf-8",
    )
    mock_acp.chmod(0o755)

    job_acp = submit_job(ws, doc_id="doc-pi-list", profile_id="acp-profile", rerun=True)
    res_acp = process_one_job(ws, worker_id="w-acp", pi_bin=str(mock_acp))
    assert res_acp is not None and res_acp["status"] == "succeeded", res_acp
    st_acp = get_job_status(ws, job_acp["job_id"])
    acp_updates = [ev for ev in st_acp["events"] if ev["event_type"] == "message_update"]
    assert len(acp_updates) == 1
    assert "ACP Extracted Rule" in acp_updates[0]["message"]
    tool_events = [ev for ev in st_acp["events"] if ev["event_type"] == "tool_call"]
    assert len(tool_events) == 3
    for tev in tool_events:
        assert tev["payload"]["status"] == "done"
        assert tev["payload"]["tool_name"] == "bash"
    assert tool_events[0]["payload"]["args"]["command"] == "cat inputs/primary.md"
    assert "Always verify" in tool_events[0]["payload"]["result_preview"]
    assert tool_events[1]["payload"]["args"]["command"] == "ls -la"
    assert "primary.md" in tool_events[1]["payload"]["result_preview"]
    assert tool_events[2]["payload"]["args"]["command"] == "pwd"
    assert "/tmp/snap" in tool_events[2]["payload"]["result_preview"]



def test_acp_in_session_validation_repair(tmp_path: Path) -> None:
    import yaml
    from kb_cli.core.extraction.queue import get_job_status, submit_job
    from kb_cli.core.extraction.worker import process_one_job

    ws = tmp_path / "ws"
    _setup_workspace_with_profile(ws, bind_scenario="requirement_spec")
    kb_yaml = ws / "kb-cli.yaml"
    cfg_data = yaml.safe_load(kb_yaml.read_text(encoding="utf-8"))
    cfg_data["extraction"]["profiles"]["acp-profile"] = {
        "agent": "acp",
        "model": "openai/gpt-4o-mini",
        "prompt": "Extract",
        "skills": ["extract-project-knowledge"],
    }
    kb_yaml.write_text(yaml.safe_dump(cfg_data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    f = tmp_path / "doc.md"
    f.write_text("# Spec\n\nRule: Always verify inputs.\n", encoding="utf-8")
    doc_id = "doc-acp-repair"
    _invoke_json(ws, ["ingest", "--path", str(f), "--type", "product_doc/requirement_spec", "--doc", doc_id])
    _invoke_json(ws, ["normalize", "--doc", doc_id])
    _invoke_json(ws, ["meta", "--doc", doc_id])

    mock_acp_repair = tmp_path / "mock_acp_repair.py"
    mock_acp_repair.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

snap = Path(os.environ["KB_EXTRACT_SNAPSHOT_DIR"])
prompt_count = 0
for raw in sys.stdin:
    req = json.loads(raw)
    mid = req["id"]
    method = req["method"]
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": 1}}), flush=True)
    elif method == "session/new":
        assert Path(req["params"]["cwd"]) == Path.cwd() == snap.parents[2] / "kb"
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"sessionId": "sess-repair"}}), flush=True)
    elif method == "session/prompt":
        prompt_count += 1
        text = req["params"]["prompt"][0]["text"]
        assert str(snap / "inputs" / "manifest.json") in text
        assert str(snap / "candidate.json") in text
        lines = (snap / "inputs" / "primary.md").read_text(encoding="utf-8").splitlines()
        quote = next(ln for ln in lines if "Always verify" in ln)
        line_no = lines.index(quote) + 1
        if prompt_count == 1:
            # First turn intentionally has wrong quote/line so validation fails
            cand = {
                "schema_version": "1.0",
                "items": [{
                    "kind": "fact",
                    "title": "Rule",
                    "content": "Verify inputs.",
                    "evidences": [{"input_id": "primary", "start_line": 1, "end_line": 1, "quote": "WRONG QUOTE"}],
                }],
            }
        else:
            # Second turn in same session receives validation error and repairs it
            assert "does not match" in text
            cand = {
                "schema_version": "1.0",
                "items": [{
                    "kind": "fact",
                    "title": "Rule",
                    "content": "Verify inputs.",
                    "evidences": [{"input_id": "primary", "start_line": line_no, "end_line": line_no, "quote": quote}],
                }],
            }
        (snap / "candidate.json").write_text(json.dumps(cand), encoding="utf-8")
        print(json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"stopReason": "end_turn"}}), flush=True)
""",
        encoding="utf-8",
    )
    mock_acp_repair.chmod(0o755)

    job = submit_job(ws, doc_id=doc_id, profile_id="acp-profile")
    res = process_one_job(ws, worker_id="w-repair", pi_bin=str(mock_acp_repair))
    assert res is not None and res["status"] == "succeeded", res
    st = get_job_status(ws, job["job_id"])
    repair_evs = [ev for ev in st["events"] if ev["event_type"] == "repair_requested"]
    assert len(repair_evs) == 1
    assert "repair (1/2)" in repair_evs[0]["message"]

    rerun = submit_job(ws, doc_id=doc_id, profile_id="acp-profile", rerun=True)
    assert rerun["job_id"] != job["job_id"]
    res = process_one_job(ws, worker_id="w-repair", pi_bin=str(mock_acp_repair))
    assert res is not None and res["status"] == "succeeded", res
    for task in (job, rerun):
        assert (ws / ".kb-cli" / "extract" / task["job_id"] / "candidate.json").is_file()



def test_migrate_inline_extractions_idempotent(tmp_path: Path) -> None:
    ws = tmp_path / "ws_migrate_inline"
    _invoke_json(ws, ["init"])
    doc_dir = ws / "kb" / "docs" / "product_doc" / "requirement_spec" / "doc-legacy"
    doc_dir.mkdir(parents=True)
    legacy_md = (
        "# Legacy Doc\n\nBody text.\n\n"
        "<!-- kb-cli:extraction:start -->\n## Agent 知识提炼\n- Old\n<!-- kb-cli:extraction:end -->\n"
    )
    (doc_dir / "doc.md").write_text(legacy_md, encoding="utf-8")

    dry = _invoke_json(ws, ["migrate-inline-extractions", "--dry-run"])
    assert dry["data"]["dry_run"] is True
    assert dry["data"]["modified_docs"] == 1
    assert dry["data"]["doc_ids"] == ["doc-legacy"]
    assert "<!-- kb-cli:extraction:start -->" in (doc_dir / "doc.md").read_text(encoding="utf-8")

    applied = _invoke_json(ws, ["migrate-inline-extractions"])
    assert applied["data"]["dry_run"] is False
    assert applied["data"]["modified_docs"] == 1
    cleaned = (doc_dir / "doc.md").read_text(encoding="utf-8")
    assert "<!-- kb-cli:extraction:start -->" not in cleaned
    assert "# Legacy Doc" in cleaned and "Body text." in cleaned

    second = _invoke_json(ws, ["migrate-inline-extractions"])
    assert second["data"]["modified_docs"] == 0
    assert second["data"]["doc_ids"] == []


def _setup_workspace(tmp_path: Path) -> tuple[Path, str]:
    ws = tmp_path / "ws"
    init_workspace(ws)

    # Add extraction profiles to kb-cli.yaml while keeping comments
    kb_yaml = ws / "kb-cli.yaml"
    kb_yaml.write_text(
        """# Workspace config comment
version: "1.1"
web:
  port: 8765
search:
  default_status: "published"
  include_needs_review: true # keep reviewable
extraction:
  max_concurrent_jobs: 1
  profiles:
    project-knowledge:
      agent: pi
      model: "openai/gpt-4o-mini"
      startup_prompt: |
        Extract business rules.
      skills:
        - extract-project-knowledge
      timeout_sec: 1800
      max_attempts: 3
""",
        encoding="utf-8",
    )

    # Create a local_dir source with one markdown doc
    src_dir = tmp_path / "local_docs"
    src_dir.mkdir()
    (src_dir / "expense_spec.md").write_text(
        "# Expense Spec\n\n## Approval Rules\nExpenses above 5000 require VP approval.\n",
        encoding="utf-8",
    )
    add_source(
        ws,
        source_id="local-prod",
        source_type="local_dir",
        path=str(src_dir),
        category="product_doc",
        scenario="requirement_spec",
    )
    run_pipeline(ws, source_id="local-prod")

    # Find generated doc_id
    meta_files = list((ws / "kb" / "docs").glob("*/*/*/doc.meta.json"))
    assert len(meta_files) == 1
    meta = json.loads(meta_files[0].read_text(encoding="utf-8"))
    return ws, meta["doc_id"]



def test_extraction_queue_idempotency_events_and_job_scoped_merge(tmp_path: Path) -> None:
    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    doc = client.get(f"/api/docs/{doc_id}").json()
    rev = doc["meta"]["governance"]["revision"]

    # Profiles
    prof_res = client.get("/api/extraction/profiles")
    assert prof_res.status_code == 200
    assert "project-knowledge" in prof_res.json()["profiles"]

    # Single doc with stale revision -> 409
    stale_sub = client.post(
        "/api/extraction/jobs",
        json={"docs": [{"doc_id": doc_id, "expected_revision": rev + 5}], "profile_id": "project-knowledge"},
    )
    assert stale_sub.status_code == 409

    # Idempotent submission
    idem_key = "test-idem-001"
    body = {"docs": [{"doc_id": doc_id, "expected_revision": rev}], "profile_id": "project-knowledge", "mode": "submit"}
    sub1 = client.post("/api/extraction/jobs", headers={"Idempotency-Key": idem_key}, json=body)
    assert sub1.status_code == 202
    job_id = sub1.json()["results"][0]["job_id"]
    assert sub1.json()["results"][0]["outcome"] == "queued"

    # Replay with same Idempotency-Key returns identical response
    sub2 = client.post("/api/extraction/jobs", headers={"Idempotency-Key": idem_key}, json=body)
    assert sub2.status_code == 202
    assert sub2.json() == sub1.json()

    # Batch submission without idem key shows already_active + revision_conflict
    batch = client.post(
        "/api/extraction/jobs",
        json={
            "docs": [
                {"doc_id": doc_id, "expected_revision": rev},
                {"doc_id": "missing-doc", "expected_revision": 1},
            ],
            "profile_id": "project-knowledge",
        },
    )
    assert batch.status_code == 202
    outcomes = {r["doc_id"]: r["outcome"] for r in batch.json()["results"]}
    assert outcomes[doc_id] == "already_active"
    assert outcomes["missing-doc"] == "not_found"

    # Incremental after_event cursor
    detail1 = client.get(f"/api/extraction/jobs/{job_id}?after_event=0").json()
    assert len(detail1["events"]) == 1
    cursor = detail1["last_event_id"]

    # Simulate worker producing a pending_merge candidate + second event
    jdir = extraction_job_dir(ws, job_id)
    (jdir / "candidate.validated.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "items": [
                    {
                        "kind": "fact",
                        "title": "Rule 1",
                        "content": "Validated rule content.",
                        "evidences": [{"input_id": "primary", "start_line": 1, "end_line": 1, "quote": doc["content"].splitlines()[0]}],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    from sqlalchemy import update as sa_update
    from kb_cli.core.models.jobs import ExtractionJob

    conn = open_jobs_db(ws)
    try:
        conn.execute(
            sa_update(ExtractionJob)
            .where(ExtractionJob.job_id == job_id)
            .values(status="pending_merge", phase="pending_merge", heartbeat_at=utc_now_iso())
        )
        append_job_event(conn, job_id, phase="pending_merge", event_type="candidate_ready", message="Candidate ready for merge.")
        conn.commit()
    finally:
        conn.close()

    detail2 = client.get(f"/api/extraction/jobs/{job_id}?after_event={cursor}").json()
    assert len(detail2["events"]) == 1
    assert detail2["events"][0]["event_type"] == "candidate_ready"

    # Merge via job_id
    merge_res = client.post(
        f"/api/docs/{doc_id}/merge",
        json={"expected_revision": rev, "action": "accept_candidate", "job_id": job_id},
    )
    assert merge_res.status_code == 200
    assert merge_res.json()["revision"] == rev + 1

    # Verify job is succeeded and doc has standalone extraction.md without inline markers
    after_job = client.get(f"/api/extraction/jobs/{job_id}").json()
    assert after_job["job"]["status"] == "succeeded"
    after_doc = client.get(f"/api/docs/{doc_id}").json()
    assert "<!-- kb-cli:extraction:start -->" not in after_doc["content"]
    assert "## Agent 知识提炼" in (after_doc["extraction_md"] or "")
    assert after_doc["llm_processing_state"] == "current"

    # Verify Web save does not re-inject inline extraction markers
    save_res = client.put(
        f"/api/docs/{doc_id}",
        json={"expected_revision": after_doc["meta"]["governance"]["revision"], "content": doc["content"] + "\nHuman note.\n"},
    )
    assert save_res.status_code == 200
    saved_doc = client.get(f"/api/docs/{doc_id}").json()
    assert "<!-- kb-cli:extraction:start -->" not in saved_doc["content"]
    assert "## Agent 知识提炼" in (saved_doc["extraction_md"] or "")



def test_web_submitted_job_claimed_by_worker_and_heartbeat_visible(tmp_path: Path) -> None:
    from kb_cli.core.extraction.queue import claim_next_job, upsert_worker_heartbeat

    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))
    doc = client.get(f"/api/docs/{doc_id}").json()
    rev = doc["meta"]["governance"]["revision"]

    sub = client.post(
        "/api/extraction/jobs",
        json={"docs": [{"doc_id": doc_id, "expected_revision": rev}], "profile_id": "project-knowledge"},
    )
    assert sub.status_code == 202
    job_id = sub.json()["results"][0]["job_id"]

    claimed = claim_next_job(ws, worker_id="worker-test-1")
    assert claimed is not None
    assert claimed["job_id"] == job_id

    upsert_worker_heartbeat(ws, "worker-test-1", status="idle")
    health = client.get("/api/health").json()
    assert health["worker_heartbeat"] is not None
    assert health["worker_heartbeat"]["worker_id"] == "worker-test-1"
    assert health["worker_heartbeat"]["last_heartbeat_at"]



def test_web_enqueue_worker_mock_pi_validate_and_web_merge_e2e(tmp_path: Path) -> None:
    from kb_cli.core.extraction.worker import process_one_job

    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    # Human edit diverges from machine_body_hash so worker produces pending_merge with candidate.validated.json
    doc_before = client.get(f"/api/docs/{doc_id}").json()
    rev = doc_before["meta"]["governance"]["revision"]
    put_res = client.put(
        f"/api/docs/{doc_id}",
        json={"expected_revision": rev, "content": doc_before["content"] + "\nHuman note.\n"},
    )
    assert put_res.status_code == 200
    rev = put_res.json()["revision"]

    # Create mock Pi executable that writes valid candidate JSON citing primary.md
    mock_pi = tmp_path / "mock_pi.py"
    mock_pi.write_text(
        """#!/usr/bin/env python3
import json, os
from pathlib import Path

snap = Path(os.environ["KB_EXTRACT_SNAPSHOT_DIR"])
primary_lines = (snap / "inputs" / "primary.md").read_text(encoding="utf-8").splitlines()
snippet = next((ln for ln in primary_lines if ln.strip()), "Overview")
line_no = next((i + 1 for i, ln in enumerate(primary_lines) if ln == snippet), 1)
payload = {
    "schema_version": "1.0",
    "items": [
        {
            "kind": "fact",
            "title": "Extracted Rule",
            "content": f"Verified: {snippet}",
            "evidences": [
                {"input_id": "primary", "start_line": line_no, "end_line": line_no, "quote": snippet}
            ],
        }
    ],
}
print(json.dumps({
    "type": "message_end",
    "message": {
        "role": "assistant",
        "provider": "anthropic",
        "model": "claude-sonnet-4-20250514",
        "content": [{"type": "text", "text": "Extraction complete."}],
        "usage": {"input": 120, "output": 45, "totalTokens": 165, "cost": {"total": 0.0012}},
    },
}), flush=True)
print(json.dumps({"type": "result", "candidate": payload}), flush=True)
""",
        encoding="utf-8",
    )
    mock_pi.chmod(0o755)

    sub = client.post(
        "/api/extraction/jobs",
        json={"docs": [{"doc_id": doc_id, "expected_revision": rev}], "profile_id": "project-knowledge"},
    )
    assert sub.status_code == 202
    job_id = sub.json()["results"][0]["job_id"]

    w_res = process_one_job(ws, worker_id="w-e2e", lease_sec=60, pi_bin=str(mock_pi))
    assert w_res is not None
    assert w_res["status"] == "pending_merge"

    job_detail = client.get(f"/api/extraction/jobs/{job_id}").json()["job"]
    assert job_detail["model"] == "anthropic/claude-sonnet-4-20250514"
    assert job_detail["usage"]["input_tokens"] == 120
    assert job_detail["usage"]["output_tokens"] == 45
    assert job_detail["usage"]["total_tokens"] == 165

    # Web GET /api/docs/{doc_id} must render candidate.validated.json into candidate_content
    doc_pending = client.get(f"/api/docs/{doc_id}").json()
    assert doc_pending["pending_extraction_job"]["job_id"] == job_id
    assert "Extracted Rule" in doc_pending["pending_extraction_job"]["candidate_content"]

    # Web GET /api/reports/validation must include pending_merge without KeyError
    rep = client.get("/api/reports/validation")
    assert rep.status_code == 200
    assert any(p["job_id"] == job_id for p in rep.json()["pending_merge"])

    # Web POST /api/docs/{doc_id}/merge must accept worker's candidate.validated.json
    merge_res = client.post(
        f"/api/docs/{doc_id}/merge",
        json={"expected_revision": rev, "action": "accept_candidate", "job_id": job_id},
    )
    assert merge_res.status_code == 200
    doc_after = client.get(f"/api/docs/{doc_id}").json()
    assert doc_after["llm_processing_state"] == "current"
    assert "<!-- kb-cli:extraction:start -->" not in doc_after["content"]
    assert "## Agent 知识提炼" in (doc_after["extraction_md"] or "")
    assert len(doc_after["extraction"]["items"]) == 1



def test_cli_web_submit_retry_parity_and_superseded_guard(tmp_path: Path) -> None:
    ws, doc_id = _setup_workspace(tmp_path)
    client = TestClient(create_app(ws))

    profs = client.get("/api/extraction/profiles").json()
    assert "acp" in profs["available_agents"]

    rev = client.get(f"/api/docs/{doc_id}").json()["meta"]["governance"]["revision"]
    sub = client.post(
        "/api/extraction/jobs",
        json={"docs": [{"doc_id": doc_id, "expected_revision": rev}], "profile_id": "project-knowledge"},
    )
    assert sub.status_code == 202
    job_id = sub.json()["results"][0]["job_id"]
    assert job_id.startswith("enh-")

    from sqlalchemy import update as sa_update
    from kb_cli.core.models.jobs import ExtractionJob

    # Failed job retry copies snapshot directory instead of sharing snapshot_dir.
    conn = open_jobs_db(ws)
    try:
        conn.execute(
            sa_update(ExtractionJob)
            .where(ExtractionJob.job_id == job_id)
            .values(status="failed", active_doc_id=None)
        )
        conn.commit()
    finally:
        conn.close()

    retried = client.post(f"/api/extraction/jobs/{job_id}/retry")
    assert retried.status_code == 202
    retry_id = retried.json()["job_id"]
    assert retry_id.startswith("enh-") and retry_id != job_id
    assert retried.json()["snapshot_dir"] != str(extraction_job_dir(ws, job_id))
    assert (Path(retried.json()["snapshot_dir"]) / "inputs" / "manifest.json").is_file()

    # Superseded job cannot be retried via Web or CLI.
    conn = open_jobs_db(ws)
    try:
        conn.execute(
            sa_update(ExtractionJob)
            .where(ExtractionJob.job_id == retry_id)
            .values(status="superseded", active_doc_id=None)
        )
        conn.commit()
    finally:
        conn.close()
    sup_retry = client.post(f"/api/extraction/jobs/{retry_id}/retry")
    assert sup_retry.status_code == 409
    assert sup_retry.json()["detail"]["code"] == "INVALID_JOB_STATE"



def test_remote_worker_streams_turn_events_and_normalized_usage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    from kb_cli.core.extraction.worker import run_remote_worker

    ws, doc_id = _setup_workspace(tmp_path)
    app = create_app(ws, start_builtin_worker=False)
    client = TestClient(app)
    rev = client.get(f"/api/docs/{doc_id}").json()["meta"]["governance"]["revision"]

    sub = client.post(
        "/api/extraction/jobs",
        json={"docs": [{"doc_id": doc_id, "expected_revision": rev}], "profile_id": "project-knowledge"},
    )
    assert sub.status_code == 202
    job_id = sub.json()["results"][0]["job_id"]

    mock_pi = tmp_path / "mock_remote_pi.py"
    mock_pi.write_text(
        """#!/usr/bin/env python3
import json, os
from pathlib import Path

snap = Path(os.environ["KB_EXTRACT_SNAPSHOT_DIR"])
primary_lines = (snap / "inputs" / "primary.md").read_text(encoding="utf-8").splitlines()
snippet = next((ln for ln in primary_lines if ln.strip()), "Overview")
line_no = next((i + 1 for i, ln in enumerate(primary_lines) if ln == snippet), 1)
print(json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "Analyzing document..."}}), flush=True)
print(json.dumps({
    "type": "message_end",
    "message": {
        "role": "assistant",
        "provider": "openai",
        "model": "gpt-4o-mini",
        "content": [{"type": "text", "text": "Analyzing document... done."}],
        "usage": {"inputTokens": 200, "outputTokens": 50, "totalTokens": 250, "cost": 0.0025},
    },
}), flush=True)
print(json.dumps({"type": "agent_end", "messages": [{"role": "assistant"}]}), flush=True)
print(json.dumps({"type": "result", "candidate": {
    "schema_version": "1.0",
    "items": [{"kind": "fact", "title": "Remote Rule", "content": "Extracted remotely.", "evidences": [{"input_id": "primary", "start_line": line_no, "end_line": line_no, "quote": snippet}]}],
}}), flush=True)
""",
        encoding="utf-8",
    )
    mock_pi.chmod(0o755)

    # Route httpx.Client used by run_remote_worker through FastAPI TestClient
    monkeypatch.setattr(httpx, "Client", lambda *args, **kwargs: TestClient(app))
    res = run_remote_worker("http://testserver:8765", worker_id="w-remote-test", once=True, pi_bin=str(mock_pi))
    assert res["processed_count"] == 1
    assert res["results"][0]["status"] == "succeeded"

    detail = client.get(f"/api/extraction/jobs/{job_id}").json()
    assert detail["job"]["model"] == "openai/gpt-4o-mini"
    assert detail["job"]["usage"]["input_tokens"] == 200
    assert detail["job"]["usage"]["output_tokens"] == 50
    assert detail["job"]["usage"]["total_tokens"] == 250
    event_types = [e["event_type"] for e in detail["events"]]
    assert "message_update" in event_types
    assert "agent_end" in event_types

