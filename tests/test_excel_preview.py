from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import app as app_module
from openpyxl import Workbook


class FakeIdentity:
    def __init__(self, user_id: int, role: str = "user"):
        self.user = SimpleNamespace(id=user_id, role=role)

    def current_user(self):
        return self.user

    def has_feature(self, _feature: str) -> bool:
        return True


def _write_workbook(path: Path, rows: list[list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "数据"
    for row in rows:
        sheet.append(row)
    workbook.save(path)


def test_excel_preview_lists_only_current_user_files(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "NEW_DIR", tmp_path)
    monkeypatch.setattr(app_module, "IDENTITY", FakeIdentity(1))

    current = app_module._ensure_user_excel_dir(1) / "current.xlsx"
    other = app_module._ensure_user_excel_dir(2) / "other.xlsx"
    _write_workbook(current, [["名称"], ["A"]] )
    _write_workbook(other, [["名称"], ["B"]])

    items = app_module._list_preview_excel_files()

    assert [item["filename"] for item in items] == ["current.xlsx"]
    assert items[0]["path"] == "excel/current.xlsx"


def test_excel_preview_resolve_rejects_path_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "NEW_DIR", tmp_path)
    monkeypatch.setattr(app_module, "IDENTITY", FakeIdentity(1))

    with pytest.raises(ValueError):
        app_module._resolve_preview_excel("../other.xlsx")


def test_excel_preview_content_reads_workbook(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "NEW_DIR", tmp_path)
    monkeypatch.setattr(app_module, "IDENTITY", FakeIdentity(1))

    path = app_module._ensure_user_excel_dir(1) / "sample.xlsx"
    _write_workbook(path, [["名称", "状态"], ["A", "启用"], ["B", "禁用"]])
    resolved = app_module._resolve_preview_excel("excel/sample.xlsx")

    payload = app_module._read_excel_preview_payload(resolved, "数据", 10, 0)

    assert payload["sheets"] == ["数据"]
    assert payload["total_rows"] == 2
    assert payload["headers"] == ["名称", "状态"]
    assert payload["rows"] == [["A", "启用"], ["B", "禁用"]]


def test_excel_preview_content_evaluates_sum_formula(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "NEW_DIR", tmp_path)
    monkeypatch.setattr(app_module, "IDENTITY", FakeIdentity(1))

    path = app_module._ensure_user_excel_dir(1) / "sum.xlsx"
    _write_workbook(path, [["名称", "费用"], ["A", 1], ["B", 2], ["合计", "=SUM(B2:B3)"]])
    resolved = app_module._resolve_preview_excel("excel/sum.xlsx")

    payload = app_module._read_excel_preview_payload(resolved, "数据", 10, 0)

    assert payload["total_rows"] == 3
    assert payload["rows"][2] == ["合计", 3]


def test_excel_preview_search_finds_formula_result(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "NEW_DIR", tmp_path)
    monkeypatch.setattr(app_module, "IDENTITY", FakeIdentity(1))

    path = app_module._ensure_user_excel_dir(1) / "search.xlsx"
    _write_workbook(path, [["名称", "费用"], ["A", 1], ["B", 2], ["合计", "=SUM(B2:B3)"]])
    resolved = app_module._resolve_preview_excel("excel/search.xlsx")

    payload = app_module._search_excel_preview_payload(resolved, "3")

    assert payload["total_matches"] == 1
    assert payload["matches"][0]["sheet"] == "数据"
    assert payload["matches"][0]["row"] == 4
    assert payload["matches"][0]["value"] == 3


def test_excel_preview_search_endpoint_returns_matches(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "NEW_DIR", tmp_path)
    monkeypatch.setattr(app_module, "IDENTITY", FakeIdentity(1))

    path = app_module._ensure_user_excel_dir(1) / "search-endpoint.xlsx"
    _write_workbook(path, [["名称"], ["Alpha"], ["alphabet"], ["Beta"]])

    with app_module.app.test_request_context(
        "/api/excel-preview/search?file=excel/search-endpoint.xlsx&q=alpha&entire_cell=1"
    ):
        response = app_module.api_excel_preview_search()

    assert response.status_code == 200
    assert response.get_json()["data"]["total_matches"] == 1


def test_excel_preview_delete_endpoint_removes_file(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "NEW_DIR", tmp_path)
    monkeypatch.setattr(app_module, "IDENTITY", FakeIdentity(1))

    path = app_module._ensure_user_excel_dir(1) / "delete-me.xlsx"
    _write_workbook(path, [["A"]])

    with app_module.app.test_request_context(
        f"/api/excel-preview/file?file={quote('excel/delete-me.xlsx')}",
        method="DELETE",
    ):
        response = app_module.api_excel_preview_delete()

    assert response.status_code == 200
    assert response.get_json()["data"]["filename"] == "delete-me.xlsx"
    assert not path.exists()


def test_excel_preview_policy_is_stored_per_user(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "NEW_DIR", tmp_path)
    monkeypatch.setattr(app_module, "IDENTITY", FakeIdentity(7))

    app_module._save_excel_preview_policy(
        {"enabled": True, "auto_cleanup": False, "retention_days": 45, "last_cleanup_at": ""}
    )
    policy = app_module._load_excel_preview_policy()

    assert policy["enabled"] is True
    assert policy["retention_days"] == 45
    assert (
        tmp_path
        / "config"
        / "preferences"
        / "users"
        / "7"
        / "excel_preview.json"
    ).exists()
