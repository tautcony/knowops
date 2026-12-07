"""Comprehensive tests for Phase 2: rich parsers, multi-unit splitting, extraction queue, Pi adapter, validator, and lifecycle."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import threading
import zlib
from pathlib import Path

import docx
import openpyxl
import pytest
import yaml
from typer.testing import CliRunner

from kb_cli.cli import app
from kb_cli.core.extraction.agent_adapter import AgentExecutionError, run_pi_cli_agent
from kb_cli.core.extraction.profiles import resolve_profile
from kb_cli.core.extraction.queue import (
    claim_next_job,
    get_job_status,
    jobs_db_path,
    renew_lease,
    submit_job,
)
from kb_cli.core.extraction.state import (
    compute_llm_processing_state,
)
from kb_cli.core.extraction.validator import validate_candidate
from kb_cli.core.extraction.worker import run_worker
from kb_cli.parsers.base import BaseParser
from kb_cli.parsers.ops.config_kv import ConfigKvParser
from kb_cli.parsers.docs.api import DocApiParser
from kb_cli.parsers.docs.diagram import DocDiagramParser
from kb_cli.parsers.docs.office import DocOfficeParser
from kb_cli.parsers.docs.table import DocTableParser
from kb_cli.parsers.ops.log_pattern import LogPatternParser
from kb_cli.parsers.models import ParserContext
from kb_cli.parsers.ops.release_artifact import ReleaseArtifactParser
from kb_cli.parsers.ops.release_log import ReleaseLogParser
from kb_cli.parsers.ops.release_scan import ReleaseScanParser
from kb_cli.parsers.ops.test_excel import TestExcelParser
from kb_cli.parsers.ops.test_issue import TestIssueParser

runner = CliRunner()


def _invoke_json(ws: Path, args: list[str], expect_exit: int = 0) -> dict:
    res = runner.invoke(app, ["--root", str(ws), *args, "--json"])
    assert res.exit_code == expect_exit, f"cmd={args} exit={res.exit_code} out={res.output}"
    return json.loads(res.output)


def _make_minimal_pdf(text: str) -> bytes:
    """Build a minimal valid single-page PDF containing extractable ASCII text."""
    safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 12 Tf 72 720 Td ({safe}) Tj ET".encode("latin-1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        f"4 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("latin-1") + stream + b"\nendstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for o in objs:
        offsets.append(len(out))
        out.extend(o)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets:
        out.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    out.extend(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin-1"))
    return bytes(out)


def _make_minimal_png(width: int = 2, height: int = 2) -> bytes:
    import struct

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_scanlines = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    idat = zlib.compress(raw_scanlines)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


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


# ---------------------------------------------------------------------------
# Task 1.1 & 1.2: BaseParser multi-unit splitting, doc_office, doc_table
# ---------------------------------------------------------------------------


def test_task_1_1_and_1_2_multisheet_incremental_split_and_soft_delete(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _invoke_json(ws, ["init"])
    docs_dir = ws / "kb" / "sources" / "files" / "dict"
    docs_dir.mkdir(parents=True)

    xlsx_path = docs_dir / "core_dict.xlsx"
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Sheet1"
    ws1.append(["Field", "Type", "Desc"])
    ws1.append(["user_id", "VARCHAR(32)", "User ID"])
    ws2 = wb.create_sheet("Sheet2")
    ws2.append(["Field", "Type", "Desc"])
    ws2.append(["order_id", "VARCHAR(64)", "Order ID"])
    ws3 = wb.create_sheet("Sheet3")
    ws3.append(["Field", "Type", "Desc"])
    ws3.append(["legacy_col", "INT", "Deprecated column"])
    wb.save(xlsx_path)

    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "dict-src",
                "source_type": "local_dir",
                "path": "kb/sources/files/dict",
                "path_mappings": [
                    {"glob": "**/*", "category": "product_doc", "scenario": "data_dictionary", "owner": "data-owner"}
                ],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg, allow_unicode=True), encoding="utf-8")

    p1 = _invoke_json(ws, ["pipeline", "run", "--all"])
    assert p1["data"]["ingest"]["processed"] == 3
    assert p1["data"]["index"]["indexed_docs"] == 3

    state = json.loads((ws / "kb" / "sources" / "sync-state.json").read_text(encoding="utf-8"))
    parent_file = next(iter(state["sources"]["dict-src"]["files"].values()))
    units = parent_file["units"]
    assert len(units) == 3
    sheet1_doc_id = units["sheet1"]["doc_id"]
    sheet2_doc_id = units["sheet2"]["doc_id"]
    sheet3_doc_id = units["sheet3"]["doc_id"]

    # Modify ONLY Sheet2 and remove Sheet3
    wb2 = openpyxl.Workbook()
    s1 = wb2.active
    s1.title = "Sheet1"
    s1.append(["Field", "Type", "Desc"])
    s1.append(["user_id", "VARCHAR(32)", "User ID"])
    s2 = wb2.create_sheet("Sheet2")
    s2.append(["Field", "Type", "Desc"])
    s2.append(["order_id", "VARCHAR(64)", "Updated Order ID"])
    wb2.save(xlsx_path)

    p2 = _invoke_json(ws, ["pipeline", "run", "--all"])
    assert p2["data"]["ingest"]["skipped_units"] == 1  # Sheet1 skipped
    assert p2["data"]["ingest"]["processed"] == 1      # Sheet2 reprocessed
    assert p2["data"]["ingest"]["deprecated_units"] == 1  # Sheet3 deprecated
    assert p2["data"]["meta"]["updated"] == [sheet2_doc_id]

    sheet3_meta = json.loads((ws / "kb" / "docs" / "product_doc" / "data_dictionary" / sheet3_doc_id / "doc.meta.json").read_text(encoding="utf-8"))
    assert sheet3_meta["governance"]["status"] == "deprecated"
    sheet1_meta = json.loads((ws / "kb" / "docs" / "product_doc" / "data_dictionary" / sheet1_doc_id / "doc.meta.json").read_text(encoding="utf-8"))
    assert sheet1_meta["governance"]["revision"] == 1


def test_task_1_2_doc_office_docx_and_pdf(tmp_path: Path) -> None:
    d_path = tmp_path / "req_spec.docx"
    document = docx.Document()
    document.add_heading("1. Overview", level=1)
    document.add_paragraph("System handles reimbursement approval with code KP_REIMB_001. " + ("x" * 1400))
    document.add_heading("2. Constraints", level=1)
    tbl = document.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Limit"
    tbl.cell(0, 1).text = "Value"
    tbl.cell(1, 0).text = "MaxAmount"
    tbl.cell(1, 1).text = "5000 " + ("y" * 1400)
    document.save(str(d_path))

    parser = DocOfficeParser()
    assert isinstance(parser, BaseParser)
    units = parser.parse(d_path, ParserContext(category="product_doc", scenario="requirement_spec"))
    assert len(units) == 2
    assert units[0].sub_key is not None
    assert "KP_REIMB_001" in units[0].entities
    assert "MaxAmount" in units[1].content

    pdf_path = tmp_path / "design.pdf"
    pdf_path.write_bytes(_make_minimal_pdf("Architecture design ORA-01555"))
    pdf_units = parser.parse(pdf_path, ParserContext(category="product_doc", scenario="tech_design"))
    assert len(pdf_units) == 1
    assert "ORA-01555" in pdf_units[0].content

    # Empty/scanned PDF should raise clear ValueError
    empty_pdf = tmp_path / "scanned.pdf"
    empty_pdf.write_bytes(_make_minimal_pdf(""))
    with pytest.raises(ValueError, match="no extractable text"):
        parser.parse(empty_pdf, ParserContext(category="product_doc", scenario="tech_design"))


# ---------------------------------------------------------------------------
# Task 1.3 & 1.4: doc_api, doc_diagram, domain parsers, normalize --reprocess
# ---------------------------------------------------------------------------


def test_task_1_3_doc_api_and_doc_diagram(tmp_path: Path) -> None:
    api_path = tmp_path / "orders_openapi.json"
    spec = {
        "openapi": "3.0.0",
        "info": {"title": "Order Service API", "version": "2.0.0"},
        "paths": {
            "/orders/{id}": {
                "get": {
                    "operationId": "getOrder",
                    "summary": "Fetch order by ID",
                    "responses": {"200": {"description": "OK"}, "404": {"description": "KP_ORD_404"}},
                }
            }
        },
        "components": {"schemas": {"Order": {"properties": {"id": {"type": "string"}}, "required": ["id"]}}},
    }
    api_path.write_text(json.dumps(spec), encoding="utf-8")
    api_units = DocApiParser().parse(api_path, ParserContext(category="product_doc", scenario="online_api"))
    assert len(api_units) == 1
    assert "/orders/{id}" in api_units[0].content
    assert "KP_ORD_404" in api_units[0].entities

    # Diagram localization end-to-end
    ws = tmp_path / "ws"
    _invoke_json(ws, ["init"])
    diag_dir = ws / "kb" / "sources" / "files" / "arch"
    diag_dir.mkdir(parents=True)
    (diag_dir / "system_arch.png").write_bytes(_make_minimal_png(16, 8))
    (diag_dir / "flow.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg"><text>GatewayService</text><text>OrderDB</text></svg>',
        encoding="utf-8",
    )
    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "arch-src",
                "source_type": "local_dir",
                "path": "kb/sources/files/arch",
                "path_mappings": [
                    {"glob": "**/*", "category": "product_doc", "scenario": "overall_arch", "owner": "arch"}
                ],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg, allow_unicode=True), encoding="utf-8")
    res = _invoke_json(ws, ["pipeline", "run", "--all"])
    assert res["data"]["index"]["indexed_docs"] == 2

    arch_docs = list((ws / "kb" / "docs" / "product_doc" / "overall_arch").iterdir())
    assert len(arch_docs) == 2
    assert any((d / "assets" / "system_arch.png").is_file() for d in arch_docs)
    assert any("./assets/system_arch.png" in (d / "doc.md").read_text(encoding="utf-8") for d in arch_docs)
    assert any("GatewayService" in (d / "doc.md").read_text(encoding="utf-8") for d in arch_docs)


def test_task_1_4_domain_parsers_and_normalize_reprocess(tmp_path: Path) -> None:
    from kb_cli.core.pipeline.ingest import _redact_unit

    log_f = tmp_path / "app.log"
    log_f.write_text("2026-01-01 ERROR KP_TX_900 password=Secret999! NullPointerException\n", encoding="utf-8")
    lu = _redact_unit(LogPatternParser().parse(log_f, ParserContext(category="log", scenario="online_log"))[0])
    assert "Secret999!" not in lu.content
    assert lu.redacted_count >= 1
    assert "KP_TX_900" in lu.entities

    cfg_f = tmp_path / "app.properties"
    cfg_f.write_text("db.host=10.0.0.1\ndb.password=MyPass123\n", encoding="utf-8")
    cu = _redact_unit(ConfigKvParser().parse(cfg_f, ParserContext(category="other", scenario="config_files"))[0])
    assert "MyPass123" not in cu.content
    assert cu.redacted_count >= 1
    assert "db.host" in cu.entities

    tc_f = tmp_path / "cases.csv"
    tc_f.write_text("id,title,expected\nTC-001,Login,Success\n", encoding="utf-8")
    tu = TestExcelParser().parse(tc_f, ParserContext(category="test", scenario="standard_test_cases"))[0]
    assert "TC-001" in tu.entities

    iss_f = tmp_path / "bug.md"
    iss_f.write_text("# BUG-101\n\nOccurred with ERR_DISK_FULL.\n", encoding="utf-8")
    iu = TestIssueParser().parse(iss_f, ParserContext(category="test", scenario="defect_drill_prod_issues"))[0]
    assert "ERR_DISK_FULL" in iu.entities

    rel_log = tmp_path / "deploy.log"
    rel_log.write_text("Deploying v2.3.1 FAILED\ntoken=tok_abc123456789\n", encoding="utf-8")
    rlu = _redact_unit(ReleaseLogParser().parse(rel_log, ParserContext(category="release", scenario="deploy_log"))[0])
    assert "v2.3.1" in rlu.entities
    assert "tok_abc123456789" not in rlu.content
    assert rlu.redacted_count >= 1

    art_f = tmp_path / "bom.json"
    art_f.write_text(json.dumps({"artifacts": [{"name": "core-api", "version": "1.2.0"}]}), encoding="utf-8")
    au = ReleaseArtifactParser().parse(art_f, ParserContext(category="release", scenario="artifact_version"))[0]
    assert "core-api" in au.entities

    scan_f = tmp_path / "scan.sarif"
    scan_f.write_text(
        json.dumps({"runs": [{"results": [{"ruleId": "SEC-001", "level": "error", "message": {"text": "SQLi"}}]}]}),
        encoding="utf-8",
    )
    su = ReleaseScanParser().parse(scan_f, ParserContext(category="release", scenario="pipeline_scan_issues"))[0]
    assert "SEC-001" in su.entities

    # Verify normalize/meta do NOT have --with-llm and normalize --reprocess --category works with human lock
    help_norm = runner.invoke(app, ["normalize", "--help"])
    assert "--with-llm" not in help_norm.output
    help_meta = runner.invoke(app, ["meta", "--help"])
    assert "--with-llm" not in help_meta.output

    ws = tmp_path / "ws_reproc"
    _invoke_json(ws, ["init"])
    pdir = ws / "kb" / "sources" / "files" / "p"
    pdir.mkdir(parents=True)
    (pdir / "req.md").write_text("# Req\n\n### Skipped Heading\n\n```\nunclosed\n", encoding="utf-8")
    reg = {
        "version": "1.1",
        "sources": [
            {
                "source_id": "p",
                "source_type": "local_dir",
                "path": "kb/sources/files/p",
                "path_mappings": [{"glob": "**/*", "category": "product_doc", "scenario": "requirement_spec"}],
            }
        ],
    }
    (ws / "kb" / "sources" / "registry.yaml").write_text(yaml.safe_dump(reg), encoding="utf-8")
    _invoke_json(ws, ["pipeline", "run", "--all"])
    doc_dir_p = next((ws / "kb" / "docs" / "product_doc" / "requirement_spec").iterdir())
    did = doc_dir_p.name
    # Lock human edits and inject an unnormalized heading
    _invoke_json(ws, ["review", did, "--lock"])
    (doc_dir_p / "doc.md").write_text(
        "# Req\n\n#### Deep\n",
        encoding="utf-8",
    )
    rep = _invoke_json(ws, ["normalize", "--reprocess", "--category", "product_doc"])
    assert did in rep["data"]["proposed"]
    assert (doc_dir_p / "doc.md.proposed").is_file()
    assert "## Skipped Heading" in (doc_dir_p / "doc.md.proposed").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Task 2.1, 2.2, 2.3, 3.1, 3.2: Profiles, Queue, Pi Adapter, Validator, Merge
# ---------------------------------------------------------------------------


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
