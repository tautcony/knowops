"""Tests for rich document and domain parsers (multi-sheet Excel, Word, PDF, OpenAPI, Mermaid, logs, SQL)."""

from __future__ import annotations

import json
import zlib
from pathlib import Path

import docx
import openpyxl
import pytest
import yaml
from typer.testing import CliRunner

from kb_cli.cli import app
from kb_cli.parsers.base import BaseParser
from kb_cli.parsers.docs.api import DocApiParser
from kb_cli.parsers.docs.office import DocOfficeParser
from kb_cli.parsers.models import ParserContext
from kb_cli.parsers.ops.config_kv import ConfigKvParser
from kb_cli.parsers.ops.log_pattern import LogPatternParser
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

