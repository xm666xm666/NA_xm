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
        lambda _raw: [SimpleNamespace(label="test", base_url="https://test.example.com")],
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
