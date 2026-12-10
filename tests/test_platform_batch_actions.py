"""NA 信息渠道与令牌批量操作回归测试。"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, call

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

_tempdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ.setdefault("DATABASE_URL", f"sqlite:///{Path(_tempdir.name, 'platform-batch.db').as_posix()}")
os.environ["WEB_AUTO_CREATE_SCHEMA"] = "true"
os.environ["BOOTSTRAP_ADMIN_PASSWORD"] = "platform-batch-test-password-2026"

import app as server  # noqa: E402


def _invoke(kind: str, body: dict):
    with server.app.test_request_context(f"/api/platform/test/{kind}/batch", method="POST", json=body):
        result = server.api_platform_batch_action("test", kind)
    if isinstance(result, tuple):
        response, status = result
    else:
        response, status = result, result.status_code
    return status, response.get_json()


@pytest.fixture
def platform_client(monkeypatch):
    client = MagicMock()
    audit = MagicMock()
    monkeypatch.setattr(server, "_platform_site_client", lambda env: (env, {}, client))
    monkeypatch.setattr(server.IDENTITY.store, "audit", audit)
    return client, audit


def test_channel_batch_test_reports_per_channel_results(platform_client, monkeypatch):
    _client, audit = platform_client
    test_channel = MagicMock(side_effect=[
        {"success": True, "time": 1.2345, "message": "测试成功"},
        {"success": False, "message": "模型不可用"},
    ])
    monkeypatch.setitem(server.BATCH, "platform_test_channel", test_channel)

    with server.app.test_request_context("/api/platform/test/channels/batch-test", method="POST", json={"ids": [9, 7, 9]}):
        response = server.api_platform_channel_batch_test("test")
    response, status = response if isinstance(response, tuple) else (response, response.status_code)
    payload = response.get_json()

    assert status == 200
    assert payload["success"] is True
    assert payload["message"] == "批量测试完成：成功 1 项，失败 1 项"
    assert payload["data"]["total"] == 2
    assert payload["data"]["succeeded"] == 1
    assert payload["data"]["failed"] == 1
    assert payload["data"]["items"] == [
        {"id": 9, "success": True, "time": 1.2345, "message": "测试成功"},
        {"id": 7, "success": False, "message": "模型不可用"},
    ]
    assert test_channel.call_args_list == [call(_client, 9, model=""), call(_client, 7, model="")]
    assert audit.call_args.args[0] == "platform.channel.batch_tested"
    assert audit.call_args.kwargs["outcome"] == "partial"
    assert audit.call_args.kwargs["detail"]["ids"] == [9, 7]


def test_channel_batch_enable_deduplicates_and_reports_item_failure(platform_client, monkeypatch):
    _client, audit = platform_client
    update_status = MagicMock(side_effect=[{}, RuntimeError("上游拒绝操作")])
    monkeypatch.setitem(server.BATCH, "platform_update_channel_status", update_status)

    status, payload = _invoke("channels", {"action": "enable", "ids": [11, 12, 11]})

    assert status == 200
    assert payload["success"] is True
    assert payload["data"]["total"] == 2
    assert payload["data"]["succeeded"] == 1
    assert payload["data"]["failed"] == 1
    assert payload["data"]["items"] == [
        {"id": 11, "success": True},
        {"id": 12, "success": False, "message": "上游拒绝操作"},
    ]
    assert update_status.call_args_list == [call(_client, 11, 1), call(_client, 12, 1)]
    assert audit.call_args.kwargs["outcome"] == "partial"
    assert audit.call_args.kwargs["detail"]["ids"] == [11, 12]


def test_token_batch_disable_uses_one_authenticated_client(platform_client, monkeypatch):
    client, audit = platform_client
    update_status = MagicMock()
    monkeypatch.setitem(server.BATCH, "platform_update_token_status", update_status)

    status, payload = _invoke("tokens", {"action": "disable", "ids": [5, 6]})

    assert status == 200
    assert payload["data"]["succeeded"] == 2
    assert payload["data"]["failed"] == 0
    assert update_status.call_args_list == [call(client, 5, 2), call(client, 6, 2)]
    assert audit.call_args.args[0] == "platform.token.batch_status_updated"
    assert audit.call_args.kwargs["outcome"] == "success"


def test_token_batch_unlimited_updates_each_selected_token(platform_client, monkeypatch):
    client, audit = platform_client
    set_unlimited = MagicMock(side_effect=[{}, RuntimeError("上游拒绝操作")])
    monkeypatch.setitem(server.BATCH, "platform_set_token_unlimited", set_unlimited)

    status, payload = _invoke("tokens", {"action": "unlimited", "ids": [5, 6, 5]})

    assert status == 200
    assert payload["data"]["total"] == 2
    assert payload["data"]["succeeded"] == 1
    assert payload["data"]["failed"] == 1
    assert set_unlimited.call_args_list == [call(client, 5), call(client, 6)]
    assert audit.call_args.args[0] == "platform.token.batch_unlimited"
    assert audit.call_args.kwargs["outcome"] == "partial"


def test_token_unlimited_payload_disables_amount_and_token_limits():
    client = MagicMock()
    client.get_token.return_value = {"id": 5, "name": "token-a", "key": "secret"}
    client.prepare_token_payload_for_gateway.side_effect = lambda payload: payload

    server.BATCH["platform_set_token_unlimited"](client, 5)

    body = client.update_token.call_args.args[0]
    assert body["name"] == "token-a"
    assert body["amount_limit_enabled"] is False
    assert body["unlimited_quota"] is True
    assert body["input_token_limit_enabled"] is False
    assert "key" not in body
    assert client.update_token.call_args.kwargs["preserve_token_model_rate_limits"] is True


def test_token_unlimited_preserves_token_limit_fields_for_upstream_validation():
    client = MagicMock()
    client.get_token.return_value = {
        "id": 5,
        "name": "token-a",
        "input_token_limit_enabled": True,
        "input_token_period": "month",
        "input_token_limit_k": "500",
    }
    client.prepare_token_payload_for_gateway.side_effect = lambda payload: payload

    server.BATCH["platform_set_token_unlimited"](client, 5)

    body = client.update_token.call_args.args[0]
    assert body["input_token_limit_enabled"] is False
    assert body["input_token_period"] == "month"
    assert body["input_token_limit_k"] == "500"


@pytest.mark.parametrize(
    ("kind", "method_name", "audit_action"),
    [
        ("channels", "delete_channels_batch", "platform.channel.batch_deleted"),
        ("tokens", "delete_tokens_batch", "platform.token.batch_deleted"),
    ],
)
def test_batch_delete_uses_upstream_bulk_endpoint(platform_client, kind, method_name, audit_action):
    client, audit = platform_client
    delete_batch = getattr(client, method_name)
    delete_batch.return_value = 2

    status, payload = _invoke(kind, {"action": "delete", "ids": [3, 4]})

    assert status == 200
    assert payload["data"]["succeeded"] == 2
    assert payload["data"]["failed"] == 0
    assert payload["data"]["items"] == [{"id": 3, "success": True}, {"id": 4, "success": True}]
    delete_batch.assert_called_once_with([3, 4])
    assert audit.call_args.args[0] == audit_action


def test_batch_delete_reports_upstream_count_mismatch(platform_client):
    client, audit = platform_client
    client.delete_channels_batch.return_value = 1

    status, payload = _invoke("channels", {"action": "delete", "ids": [3, 4]})

    assert status == 200
    assert payload["data"]["succeeded"] == 1
    assert payload["data"]["failed"] == 1
    assert payload["data"]["items"] == []
    assert audit.call_args.kwargs["outcome"] == "partial"


@pytest.mark.parametrize(
    ("kind", "body"),
    [
        ("users", {"action": "enable", "ids": [1]}),
        ("channels", {"action": "restart", "ids": [1]}),
        ("channels", {"action": "unlimited", "ids": [1]}),
        ("channels", {"action": "enable", "ids": []}),
        ("channels", {"action": "enable", "ids": [1, "2"]}),
        ("tokens", {"action": "delete", "ids": [True]}),
    ],
)
def test_batch_action_rejects_invalid_parameters_before_connecting(monkeypatch, kind, body):
    connect = MagicMock()
    monkeypatch.setattr(server, "_platform_site_client", connect)

    status, payload = _invoke(kind, body)

    assert status == 400
    assert payload["success"] is False
    connect.assert_not_called()


@pytest.mark.parametrize("body", [
    {},
    {"ids": []},
    {"ids": [1, "2"]},
    {"ids": [True]},
])
def test_channel_batch_test_rejects_invalid_parameters_before_connecting(monkeypatch, body):
    connect = MagicMock()
    monkeypatch.setattr(server, "_platform_site_client", connect)

    with server.app.test_request_context("/api/platform/test/channels/batch-test", method="POST", json=body):
        result = server.api_platform_channel_batch_test("test")

    status, payload = result[1], result[0].get_json()
    assert status == 400
    assert payload["success"] is False
    connect.assert_not_called()


def test_channel_batch_backup_url_calls_adapter(platform_client, monkeypatch):
    client, audit = platform_client
    set_backup = MagicMock(return_value={"changed": 3, "already_active": 0, "active_backup_changed": 0})
    monkeypatch.setitem(server.BATCH, "platform_set_channel_backup_url", set_backup)

    with server.app.test_request_context(
        "/api/platform/test/channels/batch-backup-url",
        method="POST",
        json={"ids": [4, 5, 4], "backup_url": "https://backup.example.com/v1"},
    ):
        result = server.api_platform_channel_batch_backup_url("test")

    response = result
    status = response.status_code
    payload = response.get_json()
    assert status == 200
    assert payload["success"] is True
    assert payload["message"] == "批量填写备用地址完成：变更 3 项"
    set_backup.assert_called_once_with(client, [4, 5], "https://backup.example.com/v1")
    assert audit.call_args.args[0] == "platform.channel.batch_backup_url"


def test_channel_batch_endpoint_switch_calls_adapter(platform_client, monkeypatch):
    client, audit = platform_client
    switch = MagicMock(return_value={"changed": 2, "already_active": 1, "active_backup_changed": 0})
    monkeypatch.setitem(server.BATCH, "platform_switch_channel_endpoint", switch)

    with server.app.test_request_context(
        "/api/platform/test/channels/batch-active-endpoint",
        method="POST",
        json={"ids": [8, 9], "target": "backup"},
    ):
        result = server.api_platform_channel_batch_active_endpoint("test")

    response = result
    status = response.status_code
    payload = response.get_json()
    assert status == 200
    assert payload["success"] is True
    assert payload["message"] == "批量切换主备完成：变更 2 项，已处于目标 1 项"
    switch.assert_called_once_with(client, [8, 9], "backup")
    assert audit.call_args.args[0] == "platform.channel.batch_endpoint_switched"


def test_channel_batch_endpoint_switch_rejects_old_upstream(platform_client, monkeypatch):
    _client, audit = platform_client
    switch = MagicMock(side_effect=RuntimeError("当前上游版本不支持渠道主备功能"))
    monkeypatch.setitem(server.BATCH, "platform_switch_channel_endpoint", switch)

    with server.app.test_request_context(
        "/api/platform/test/channels/batch-active-endpoint",
        method="POST",
        json={"ids": [8], "target": "backup"},
    ):
        result = server.api_platform_channel_batch_active_endpoint("test")

    if isinstance(result, tuple):
        response, status = result
    else:
        response, status = result, result.status_code
    payload = response.get_json()
    assert status == 400
    assert payload["success"] is False
    assert payload["message"] == "当前上游版本不支持渠道主备功能"


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("batch-backup-url", {"ids": [1], "backup_url": " "}),
        ("batch-backup-url", {"ids": [1, True], "backup_url": "https://backup.example.com"}),
        ("batch-active-endpoint", {"ids": [1], "target": "sideways"}),
        ("batch-active-endpoint", {"ids": [1, "2"], "target": "backup"}),
    ],
)
def test_channel_endpoint_batch_rejects_invalid_parameters(monkeypatch, path, body):
    connect = MagicMock()
    monkeypatch.setattr(server, "_platform_site_client", connect)

    with server.app.test_request_context(f"/api/platform/test/channels/{path}", method="POST", json=body):
        if path == "batch-backup-url":
            result = server.api_platform_channel_batch_backup_url("test")
        else:
            result = server.api_platform_channel_batch_active_endpoint("test")

    if isinstance(result, tuple):
        response, status = result
    else:
        response, status = result, result.status_code
    payload = response.get_json()
    assert status == 400
    assert payload["success"] is False
    connect.assert_not_called()


