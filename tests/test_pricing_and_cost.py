"""Tests for model pricing sync, CRUD APIs, and extraction job cost calculation."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from kb_cli.core.config import init_workspace
from kb_cli.core.doc_utils import utc_now_iso
from kb_cli.core.pricing import (
    calculate_job_cost,
    sync_models_dev_pricing,
    upsert_model_pricing,
)
from kb_cli.web.app import create_app
from kb_cli.core.extraction.queue import open_jobs_db

FAKE_MODELS_DEV_CATALOG = {
    "anthropic": {
        "id": "anthropic",
        "name": "Anthropic",
        "models": {
            "claude-3-5-sonnet-20241022": {
                "id": "claude-3-5-sonnet-20241022",
                "name": "Claude 3.5 Sonnet",
                "cost": {"input": 3.0, "output": 15.0, "cache_read": 0.3, "cache_write": 3.75},
            },
            "claude-free": {
                "id": "claude-free",
                "name": "Claude Free",
                "cost": {"input": 0, "output": 0},
            },
        },
    },
    "deepseek": {
        "id": "deepseek",
        "name": "DeepSeek",
        "models": {
            "deepseek-v4-flash": {
                "id": "deepseek-v4-flash",
                "name": "DeepSeek V4 Flash",
                "cost": {"input": 0.15, "output": 0.6, "cache_read": 0.003},
            }
        },
    },
    "openrouter": {
        "id": "openrouter",
        "name": "OpenRouter",
        "models": {
            "claude-3-5-sonnet-20241022": {
                "id": "claude-3-5-sonnet-20241022",
                "name": "Claude 3.5 Sonnet (OpenRouter)",
                "cost": {"input": 3.3, "output": 16.5},
            },
            "custom-router-model": {
                "id": "custom-router-model",
                "name": "Custom Router Model",
                "cost": {"input": 1.0, "output": 2.0},
            },
        },
    },
}


def test_sync_and_custom_preservation(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)

    # User defines a custom override for deepseek-v4-flash
    upsert_model_pricing(
        ws,
        {
            "id": "deepseek-v4-flash",
            "name": "My Custom DeepSeek",
            "provider": "deepseek",
            "input": 0.99,
            "output": 1.99,
            "source": "custom",
        },
    )

    with patch("kb_cli.core.pricing.fetch_models_dev_raw", return_value=FAKE_MODELS_DEV_CATALOG):
        res = sync_models_dev_pricing(ws, sync_scope="common")

    models = res["state"]["models"]
    assert "claude-3-5-sonnet-20241022" in models
    assert "claude-free" not in models  # zero-cost model skipped
    assert "custom-router-model" not in models  # openrouter is not in COMMON_PROVIDERS
    # Custom price must be preserved across sync
    assert models["deepseek-v4-flash"]["source"] == "custom"
    assert models["deepseek-v4-flash"]["input"] == 0.99

    # When syncing "all", common provider ("anthropic") wins deduplication over "openrouter"
    with patch("kb_cli.core.pricing.fetch_models_dev_raw", return_value=FAKE_MODELS_DEV_CATALOG):
        res_all = sync_models_dev_pricing(ws, sync_scope="all")
    all_models = res_all["state"]["models"]
    assert "custom-router-model" in all_models
    assert all_models["claude-3-5-sonnet-20241022"]["provider"] == "anthropic"
    assert all_models["claude-3-5-sonnet-20241022"]["input"] == 3.0


def test_calculate_job_cost() -> None:
    models_map = {
        "claude-3-5-sonnet-20241022": {
            "id": "claude-3-5-sonnet-20241022",
            "input": 3.0,
            "output": 15.0,
            "cache_read": 0.3,
            "cache_write": 3.75,
        }
    }
    usage = {
        "input_tokens": 100_000,      # $0.30
        "output_tokens": 10_000,      # $0.15
        "cache_read_tokens": 50_000,  # $0.015
        "cache_write_tokens": 20_000, # $0.075
        "total_tokens": 180_000,
    }
    cost, src = calculate_job_cost("anthropic/claude-3-5-sonnet-20241022", usage, models_map)
    assert src == "pricing"
    assert cost == 0.54

    # Agent-reported positive cost takes precedence
    reported_usage = {**usage, "cost": 0.42}
    cost2, src2 = calculate_job_cost("anthropic/claude-3-5-sonnet-20241022", reported_usage, models_map)
    assert src2 == "reported"
    assert cost2 == 0.42

    # Unknown model without reported cost -> None
    cost3, src3 = calculate_job_cost("unknown-model", usage, models_map)
    assert cost3 is None
    assert src3 is None


def test_pricing_api_and_extraction_job_cost(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    init_workspace(ws)

    # Seed an extraction job in jobs.sqlite with token usage but no reported cost
    conn = open_jobs_db(ws)
    try:
        conn.execute(
            """
            INSERT INTO extraction_jobs (
                job_id, doc_id, base_revision, base_fingerprint,
                profile_id, profile_version, mode, status, phase,
                attempt, max_attempts, submitted_at, snapshot_dir,
                model, usage_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "enh_test001",
                "doc_1",
                1,
                "fp_1",
                "profile-2",
                "v1",
                "submit",
                "succeeded",
                "done",
                1,
                3,
                utc_now_iso(),
                str(ws / ".kb-cli" / "extract" / "enh_test001"),
                "deepseek-official/deepseek-v4-flash",
                json.dumps(
                    {
                        "input_tokens": 1_000_000,
                        "output_tokens": 500_000,
                        "cache_read_tokens": 0,
                        "cache_write_tokens": 0,
                        "total_tokens": 1_500_000,
                        "cost": 0.0,
                    }
                ),
            ),
        )
        conn.commit()
    finally:
        conn.close()

    client = TestClient(create_app(ws))

    # Initially no pricing configured -> job cost is None
    r_jobs = client.get("/api/extraction/jobs")
    assert r_jobs.status_code == 200
    assert r_jobs.json()["jobs"][0]["cost"] is None

    # Sync from models.dev (mocked)
    with patch("kb_cli.core.pricing.fetch_models_dev_raw", return_value=FAKE_MODELS_DEV_CATALOG):
        r_sync = client.post("/api/pricing/sync", json={"sync_scope": "common"})
    assert r_sync.status_code == 200
    sync_body = r_sync.json()
    assert sync_body["ok"] is True
    assert sync_body["added"] == 2

    # Toggle sync_enabled via PATCH /api/pricing/settings
    r_patch = client.patch("/api/pricing/settings", json={"sync_enabled": True})
    assert r_patch.status_code == 200
    assert r_patch.json()["sync_enabled"] is True

    # Now extraction job list & detail return computed cost:
    # 1M * 0.15 + 0.5M * 0.60 = 0.15 + 0.30 = 0.45
    r_jobs_after = client.get("/api/extraction/jobs")
    assert r_jobs_after.status_code == 200
    job = r_jobs_after.json()["jobs"][0]
    assert job["cost"] == 0.45
    assert job["cost_source"] == "pricing"

    r_detail = client.get("/api/extraction/jobs/enh_test001")
    assert r_detail.status_code == 200
    assert r_detail.json()["job"]["cost"] == 0.45
    assert r_detail.json()["job"]["cost_source"] == "pricing"

    # Upsert custom model & delete it via API
    r_upsert = client.post(
        "/api/pricing/models",
        json={"id": "my-local-model", "name": "Local Model", "input": 0.5, "output": 1.0},
    )
    assert r_upsert.status_code == 200
    assert "my-local-model" in r_upsert.json()["models"]

    r_del = client.delete("/api/pricing/models", params={"id": "my-local-model"})
    assert r_del.status_code == 200
    assert r_del.json()["removed"] is True
    assert "my-local-model" not in r_del.json()["models"]
