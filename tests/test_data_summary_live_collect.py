"""数据汇总实时采集接口回归测试。"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

_tempdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ.setdefault("DATABASE_URL", f"sqlite:///{Path(_tempdir.name, 'summary-live.db').as_posix()}")
os.environ["WEB_AUTO_CREATE_SCHEMA"] = "true"
os.environ["BOOTSTRAP_ADMIN_PASSWORD"] = "summary-live-test-password-2026"

import app as server  # noqa: E402


def test_collect_rejects_finalized_output_path(monkeypatch, tmp_path):
    excel_dir = tmp_path / "excel"
    excel_dir.mkdir()
    monkeypatch.setattr(server, "NEW_DIR", tmp_path)
    monkeypatch.setattr(server, "_reload_batch_modules", lambda: None)
    monkeypatch.setattr(server, "_ensure_excel_dir", lambda: excel_dir)
    monkeypatch.setitem(
        server.BATCH,
        "parse_summary_sites",
        lambda _raw, **_kwargs: [SimpleNamespace(label="test", base_url="https://test.example.com")],
    )
    collect = MagicMock()
    monkeypatch.setitem(server.BATCH, "run_data_summary_collect", collect)

    with server.app.test_request_context(
        "/api/data-summary/collect",
        method="POST",
        json={
            "sites": [{"base_url": "https://test.example.com", "env": "test"}],
            "output_path": "excel/old.xlsx",
            "staging": True,
        },
    ):
        response, status = server.data_summary_collect()

    assert status == 400
    assert response.get_json()["success"] is False
    assert "实时拉取" in response.get_json()["message"]
    collect.assert_not_called()


def test_collect_always_disables_channel_keys(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_reload_batch_modules", lambda: None)
    monkeypatch.setattr(server, "NEW_DIR", tmp_path)
    monkeypatch.setitem(
        server.BATCH,
        "parse_summary_sites",
        lambda _raw, **_kwargs: [SimpleNamespace(label="test", base_url="https://test.example.com")],
    )
    monkeypatch.setitem(server.BATCH, "default_excel_path", lambda root: root / "summary.xlsx")
    stats = SimpleNamespace(
        sites_ok=1,
        sites_failed=0,
        channels_added=1,
        tokens_added=1,
        duplicate_channels=0,
        duplicate_tokens=0,
        channels_skipped_duplicate=0,
        tokens_skipped_duplicate=0,
        channels_skipped_by_env=0,
        tokens_skipped_by_env=0,
        channels_in_sheet=1,
        tokens_in_sheet=1,
        site_results=[],
        errors=[],
        keys_fetched=0,
        keys_failed=0,
    )
    collect = MagicMock(return_value=(stats, tmp_path / "summary.xlsx"))
    monkeypatch.setitem(server.BATCH, "run_data_summary_collect", collect)

    with server.app.test_request_context(
        "/api/data-summary/collect",
        method="POST",
        json={"sites": [{"base_url": "https://test.example.com"}], "include_keys": True},
    ):
        response = server.data_summary_collect()

    assert response.get_json()["data"]["include_keys"] is False
    assert collect.call_args.kwargs["include_keys"] is False
    assert collect.call_args.kwargs["include_key_column"] is True


def test_fill_missing_items_never_requests_channel_keys(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_reload_batch_modules", lambda: None)
    monkeypatch.setattr(server, "NEW_DIR", tmp_path)
    monkeypatch.setitem(
        server.BATCH,
        "parse_summary_sites",
        lambda _raw, **_kwargs: [SimpleNamespace(label="test", base_url="https://test.example.com")],
    )
    fill = MagicMock(return_value=({"message": "补全完成"}, tmp_path / "summary.xlsx"))
    monkeypatch.setitem(server.BATCH, "fill_missing_channel_keys", fill)

    with server.app.test_request_context(
        "/api/data-summary/fill-keys",
        method="POST",
        json={"sites": [{"base_url": "https://test.example.com"}]},
    ):
        response = server.data_summary_fill_keys()

    assert response.get_json()["success"] is True
    assert fill.call_args.kwargs["include_keys"] is False
