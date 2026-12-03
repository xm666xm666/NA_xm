"""一表总览实时采集回归测试。"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

_tempdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ.setdefault("DATABASE_URL", f"sqlite:///{Path(_tempdir.name, 'overview-live.db').as_posix()}")
os.environ["WEB_AUTO_CREATE_SCHEMA"] = "true"
os.environ["BOOTSTRAP_ADMIN_PASSWORD"] = "overview-live-test-password-2026"

import app as server  # noqa: E402


def _invoke(payload):
    with server.app.test_request_context("/api/overview/collect", method="POST", json=payload):
        result = server.api_overview_collect()
    if isinstance(result, tuple):
        response, status = result
    else:
        response, status = result, result.status_code
    return status, response.get_json()


def _forbid_history_reads(monkeypatch):
    optional_source = MagicMock()
    monkeypatch.setattr(server, "_optional_source_excel", optional_source)
    resolvers = {}
    for key in ("resolve_gateway_source", "resolve_volc_rows", "resolve_azure_rows"):
        resolvers[key] = MagicMock()
        monkeypatch.setitem(server.BATCH, key, resolvers[key])
    return optional_source, resolvers


def test_collect_failure_never_falls_back_to_history(monkeypatch):
    optional_source, resolvers = _forbid_history_reads(monkeypatch)
    monkeypatch.setattr(server, "_collect_gateway_workbook", MagicMock(return_value=(None, "网关失败", None)))
    volc_collect = MagicMock(return_value=(None, "火山失败"))
    monkeypatch.setattr(server, "_run_volc_collect", volc_collect)
    monkeypatch.setattr(server, "_run_azure_collect", MagicMock(return_value=(None, "Azure 失败")))
    save = MagicMock()
    monkeypatch.setitem(server.BATCH, "save_overview_workbook", save)

    status, payload = _invoke(
        {
            "source_summary": "old-summary.xlsx",
            "source_upstream": "old-upstream.xlsx",
            "include_keys": False,
        }
    )

    assert status == 400
    assert payload["success"] is False
    assert "实时采集未获得数据" in payload["message"]
    optional_source.assert_not_called()
    for resolver in resolvers.values():
        resolver.assert_not_called()
    volc_collect.assert_called_once()
    assert volc_collect.call_args.kwargs == {"use_real_token_reference": False}
    save.assert_not_called()


def test_collect_uses_only_live_rows(monkeypatch, tmp_path):
    optional_source, resolvers = _forbid_history_reads(monkeypatch)
    monkeypatch.setattr(server, "_rel_to_root", lambda path: path.name)
    gateway_path = tmp_path / "_overview_gw_live.xlsx"
    gateway_path.write_bytes(b"live gateway")
    overview_path = tmp_path / "overview.xlsx"
    volc_rows = [{"接入点": "volc-live"}]
    azure_rows = [{"部署": "azure-live"}]
    gateway_stats = SimpleNamespace(sites_ok=1, site_results=[])
    volc_stats = SimpleNamespace(rows=volc_rows)
    azure_stats = SimpleNamespace(rows=azure_rows)
    monkeypatch.setattr(
        server,
        "_collect_gateway_workbook",
        MagicMock(return_value=(gateway_path, "", gateway_stats)),
    )
    volc_collect = MagicMock(return_value=(volc_stats, ""))
    monkeypatch.setattr(server, "_run_volc_collect", volc_collect)
    monkeypatch.setattr(server, "_run_azure_collect", MagicMock(return_value=(azure_stats, "")))
    monkeypatch.setitem(server.BATCH, "build_overview_path", MagicMock(return_value=overview_path))
    save = MagicMock()
    monkeypatch.setitem(server.BATCH, "save_overview_workbook", save)
    monkeypatch.setitem(
        server.BATCH,
        "overview_workbook_stats",
        MagicMock(return_value={"gateway_sheets": ["test-渠道管理"], "volc_rows": 1, "azure_rows": 1}),
    )
    monkeypatch.setitem(server.BATCH, "scan_channel_key_status", MagicMock(return_value={}))

    status, payload = _invoke(
        {
            "source_summary": "old-summary.xlsx",
            "source_upstream": "old-upstream.xlsx",
            "include_keys": False,
            "site_envs": ["test"],
        }
    )

    assert status == 200
    assert payload["success"] is True
    optional_source.assert_not_called()
    for resolver in resolvers.values():
        resolver.assert_not_called()
    assert volc_collect.call_args.kwargs == {"use_real_token_reference": False}
    assert save.call_args == call(
        overview_path,
        gateway_path=gateway_path,
        volc_rows=volc_rows,
        azure_rows=azure_rows,
        selected_envs={"test"},
    )
    assert not gateway_path.exists()
