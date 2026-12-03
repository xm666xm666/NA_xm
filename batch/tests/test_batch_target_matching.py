"""渠道名/模型名与令牌名批量操作回归测试。"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, call, patch

BATCH_DIR = Path(__file__).resolve().parents[1]
if str(BATCH_DIR) not in sys.path:
    sys.path.insert(0, str(BATCH_DIR))

from lib.channel_batch_delete import parse_channel_delete_rows, run_channel_batch_delete  # noqa: E402
from lib.channel_batch_status import CHANNEL_STATUS_MANUALLY_DISABLED, run_channel_batch_status  # noqa: E402
from lib.token_batch_delete import parse_token_name_group_rows, run_token_batch_delete  # noqa: E402
from lib.token_batch_status import TOKEN_STATUS_ENABLED, run_token_batch_status  # noqa: E402


CHANNELS = [
    {
        "id": 1,
        "name": "alpha",
        "group": "g1",
        "status": 2,
        "models": "model-a",
        "model_mapping": '{"model-a":"upstream-a"}',
    },
    {
        "id": 2,
        "name": "beta",
        "group": "g2",
        "status": 1,
        "models": "model-b",
        "model_mapping": '{"model-b":"shared-upstream"}',
    },
    {
        "id": 3,
        "name": "gamma",
        "group": "g3",
        "status": 1,
        "models": "model-c",
        "model_mapping": '{"model-c":"shared-upstream"}',
    },
]


def test_single_value_rows_are_accepted():
    assert parse_channel_delete_rows("alpha\nmodel-a\n") == [
        {"名称": "alpha", "分组": ""},
        {"名称": "model-a", "分组": ""},
    ]
    assert parse_token_name_group_rows("token-a\ntoken-b g2\n") == [
        {"名称": "token-a", "分组": ""},
        {"名称": "token-b", "分组": "g2"},
    ]


def test_channel_delete_matches_name_and_all_model_channels_without_duplicate_ids():
    client = MagicMock()
    client.list_all_channels.return_value = CHANNELS
    with patch("lib.channel_batch_delete.NewAPIClient", return_value=client), patch(
        "lib.channel_batch_delete.authenticate_client"
    ):
        result = run_channel_batch_delete(
            base_url="http://example.com",
            batch_text="alpha\nmodel-b\nshared-upstream\n",
            auth={"username": "a", "password": "b"},
            dry_run=True,
        )

    assert result.matched_count == 3
    assert result.skipped_count == 1
    assert [item["target_id"] for item in result.items] == [1, 2, 3]
    assert [item["matched_by"] for item in result.items] == ["name", "model", "model"]
    client.delete_channels_batch.assert_not_called()


def test_channel_status_enables_by_name_and_disables_all_upstream_model_matches():
    enable_client = MagicMock()
    enable_client.list_all_channels.return_value = CHANNELS
    with patch("lib.channel_batch_status.NewAPIClient", return_value=enable_client), patch(
        "lib.channel_batch_status.authenticate_client"
    ):
        enabled = run_channel_batch_status(
            base_url="http://example.com",
            batch_text="alpha",
            auth={"username": "a", "password": "b"},
            action="enable",
            dry_run=False,
            match_mode="name",
        )
    assert enabled.updated_count == 1
    enable_client.update_channel_status.assert_called_once_with(1, 1)

    disable_client = MagicMock()
    disable_client.list_all_channels.return_value = CHANNELS
    with patch("lib.channel_batch_status.NewAPIClient", return_value=disable_client), patch(
        "lib.channel_batch_status.authenticate_client"
    ):
        disabled = run_channel_batch_status(
            base_url="http://example.com",
            batch_text="shared-upstream",
            auth={"username": "a", "password": "b"},
            action="disable",
            dry_run=False,
            match_mode="name",
        )
    assert disabled.updated_count == 2
    assert disable_client.update_channel_status.call_args_list == [
        call(2, CHANNEL_STATUS_MANUALLY_DISABLED),
        call(3, CHANNEL_STATUS_MANUALLY_DISABLED),
    ]


def test_token_delete_and_status_accept_name_only():
    tokens = [
        {"id": 5, "name": "token-a", "group": "g1", "status": 1},
        {"id": 6, "name": "token-b", "group": "g2", "status": 2},
    ]
    delete_client = MagicMock()
    delete_client.list_all_tokens.return_value = tokens
    delete_client.delete_tokens_batch.return_value = 2
    with patch("lib.token_batch_delete.NewAPIClient", return_value=delete_client), patch(
        "lib.token_batch_delete.authenticate_client"
    ):
        deleted = run_token_batch_delete(
            base_url="http://example.com",
            batch_text="token-a\ntoken-a g1\ntoken-b g2",
            auth={"username": "a", "password": "b"},
            dry_run=False,
        )
    assert deleted.deleted_count == 2
    assert deleted.skipped_count == 1
    delete_client.delete_tokens_batch.assert_called_once_with([5, 6])

    status_client = MagicMock()
    status_client.list_all_tokens.return_value = tokens
    with patch("lib.token_batch_status.NewAPIClient", return_value=status_client), patch(
        "lib.token_batch_status.authenticate_client"
    ):
        enabled = run_token_batch_status(
            base_url="http://example.com",
            batch_text="token-b\ntoken-b g2",
            auth={"username": "a", "password": "b"},
            action="enable",
            dry_run=False,
        )
    assert enabled.updated_count == 1
    assert enabled.skipped_count == 1
    assert enabled.items[0]["group"] == "g2"
    status_client.update_token_status.assert_called_once_with(6, TOKEN_STATUS_ENABLED)
