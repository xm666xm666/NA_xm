from __future__ import annotations

import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import app as app_module


class FakeIdentity:
    def __init__(self, user_id: int, role: str = "user"):
        self.user = SimpleNamespace(id=user_id, role=role)

    def current_user(self):
        return self.user

    def has_feature(self, _feature: str) -> bool:
        return True


def test_excel_files_with_same_name_are_isolated_by_user(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "NEW_DIR", tmp_path)
    filename = "ai网关令牌及渠道列表_20261208000000.xlsx"

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(app_module._store_excel_bytes, filename, b"first-user", user_id=1)
        second_future = pool.submit(app_module._store_excel_bytes, filename, b"second-user", user_id=2)
        first = first_future.result()
        second = second_future.result()

    assert first != second
    assert first.read_bytes() == b"first-user"
    assert second.read_bytes() == b"second-user"
    assert first == tmp_path / "excel" / "users" / "1" / "excel" / filename
    assert second == tmp_path / "excel" / "users" / "2" / "excel" / filename


def test_artifact_download_cannot_read_another_users_file(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "NEW_DIR", tmp_path)
    filename = "ai网关令牌及渠道列表_20261208000000.xlsx"
    app_module._store_excel_bytes(filename, b"private", user_id=1)

    def resolve_excel_path(root, raw):
        path = (root / str(raw).replace("\\", "/")).resolve()
        path.relative_to((root / "excel").resolve())
        if not path.is_file():
            raise FileNotFoundError("文件不存在")
        return path

    monkeypatch.setattr(app_module, "IDENTITY", FakeIdentity(2))
    monkeypatch.setattr(app_module, "_ensure_batch", lambda: None)
    monkeypatch.setattr(
        app_module,
        "BATCH",
        {
            "resolve_excel_path": resolve_excel_path,
            "artifact_kind_for_filename": lambda _root, _name: "summary",
        },
    )

    with app_module.app.test_request_context(f"/api/artifacts/download?file=excel/{filename}&kind=summary"):
        response, status = app_module.api_artifacts_download()

    assert status == 400
    assert response.get_json()["success"] is False


def test_log_export_job_cannot_be_read_or_cancelled_by_another_user(monkeypatch):
    job_id = "12345678-1234-1234-1234-123456789012"
    cancel = threading.Event()
    jobs = {
        job_id: {
            "id": job_id,
            "state": "running",
            "owner_user_id": 1,
            "cancel": cancel,
            "updated_at": 1.0,
        }
    }
    monkeypatch.setattr(app_module, "_LOG_EXPORT_JOBS", jobs)
    monkeypatch.setattr(app_module, "IDENTITY", FakeIdentity(2))

    with app_module.app.test_request_context(f"/api/logs-export/jobs/{job_id}"):
        _response, status = app_module.logs_export_job(job_id)
    assert status == 404

    with app_module.app.test_request_context(f"/api/logs-export/jobs/{job_id}/cancel", method="POST"):
        _response, status = app_module.logs_export_job_cancel(job_id)
    assert status == 404
    assert not cancel.is_set()


def test_agent_thread_uses_job_owner_workspace(tmp_path, monkeypatch):
    import agent_jobs

    captured = {}

    def fake_start(job_id, load_deps, start_from=None):
        captured["job_id"] = job_id
        captured["project_dir"] = load_deps()[3]
        captured["start_from"] = start_from

    monkeypatch.setattr(app_module, "NEW_DIR", tmp_path)
    monkeypatch.setattr(agent_jobs, "start_job_thread", fake_start)
    job = SimpleNamespace(id="job-1", owner_user_id=7)

    app_module._start_agent_job_thread(job, start_from="summary")

    assert captured == {
        "job_id": "job-1",
        "project_dir": tmp_path / "excel" / "users" / "7",
        "start_from": "summary",
    }


def test_resolve_user_excel_client_path_uses_project_relative_path(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "NEW_DIR", tmp_path)
    monkeypatch.setattr(app_module, "IDENTITY", FakeIdentity(12))

    resolved = app_module._resolve_user_excel_client_path(
        "excel/users/12/excel/ai网关_20261215102730.part.xlsx"
    )

    assert resolved == tmp_path / "excel" / "users" / "12" / "excel" / "ai网关_20261215102730.part.xlsx"


def test_resolve_user_excel_client_path_rejects_other_users_file(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "NEW_DIR", tmp_path)
    monkeypatch.setattr(app_module, "IDENTITY", FakeIdentity(12))

    try:
        app_module._resolve_user_excel_client_path("excel/users/99/excel/private.xlsx")
    except ValueError as exc:
        assert "当前用户 Excel 目录" in str(exc)
    else:
        raise AssertionError("应拒绝其他用户的 Excel 路径")


def test_resolve_user_excel_client_path_accepts_basename(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "NEW_DIR", tmp_path)
    monkeypatch.setattr(app_module, "IDENTITY", FakeIdentity(12))

    resolved = app_module._resolve_user_excel_client_path("ai网关_20261215102730.part.xlsx")

    assert resolved == tmp_path / "excel" / "users" / "12" / "excel" / "ai网关_20261215102730.part.xlsx"


def test_resolve_user_excel_client_path_rejects_nested_duplicate_prefix(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "NEW_DIR", tmp_path)
    monkeypatch.setattr(app_module, "IDENTITY", FakeIdentity(12))

    try:
        app_module._resolve_user_excel_client_path(
            "excel/users/12/excel/excel/users/12/excel/ai网关_20261215102730.part.xlsx"
        )
    except ValueError as exc:
        assert "当前用户 Excel 目录" in str(exc)
    else:
        raise AssertionError("应拒绝重复拼接出的嵌套 Excel 路径")


def test_data_summary_finalize_accepts_project_relative_path(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "NEW_DIR", tmp_path)
    monkeypatch.setattr(app_module, "IDENTITY", FakeIdentity(7))
    monkeypatch.setattr(app_module, "_reload_batch_modules", lambda: None)

    part = tmp_path / "excel" / "users" / "7" / "excel" / "ai网关_20261215102730.part.xlsx"
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"staging")

    captured = {}

    def fake_publish(path):
        captured["path"] = path
        return path

    monkeypatch.setattr(app_module, "BATCH", {"publish_staging_excel": fake_publish})

    with app_module.app.test_request_context(
        "/api/data-summary/finalize",
        method="POST",
        json={"path": "excel/users/7/excel/ai网关_20261215102730.part.xlsx"},
    ):
        response = app_module.data_summary_finalize()

    assert response.status_code == 200
    assert captured["path"] == part


def test_data_summary_finalize_accepts_basename(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "NEW_DIR", tmp_path)
    monkeypatch.setattr(app_module, "IDENTITY", FakeIdentity(7))
    monkeypatch.setattr(app_module, "_reload_batch_modules", lambda: None)

    filename = "ai网关_20261215102730.part.xlsx"
    part = tmp_path / "excel" / "users" / "7" / "excel" / filename
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(b"staging")

    captured = {}

    def fake_publish(path):
        captured["path"] = path
        return path

    monkeypatch.setattr(app_module, "BATCH", {"publish_staging_excel": fake_publish})

    with app_module.app.test_request_context(
        "/api/data-summary/finalize",
        method="POST",
        json={"path": filename},
    ):
        response = app_module.data_summary_finalize()

    assert response.status_code == 200
    assert captured["path"] == part
