"""按令牌名或名称+分组批量删除令牌。"""

from __future__ import annotations

from typing import Any

from .api_client import NewAPIClient, authenticate_client
from .batch_delete_result import BatchDeleteResult
from .channel_builder import _is_header_line, _is_log_line
from .token_duplicate_checker import build_existing_index, build_name_index, token_name_group


def parse_token_name_group_rows(text: str) -> list[dict[str, str]]:
    """删除/启停行：令牌名或名称+分组；完整创建行也可。"""
    rows: list[dict[str, str]] = []
    for index, raw in enumerate((text or "").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if _is_log_line(line) or _is_header_line(line):
            continue
        if "\t" in line:
            parts = [part.strip() for part in line.split("\t") if part.strip()]
        else:
            parts = line.split()
        rows.append({"名称": parts[0], "分组": parts[1] if len(parts) > 1 else ""})
    return rows


def find_token_match(
    row: dict[str, str],
    pair_index: dict[tuple[str, str], dict[str, Any]],
    name_index: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    name = str(row.get("名称") or row.get("name") or "").strip()
    group = str(row.get("分组") or row.get("group") or "").strip()
    if group:
        return pair_index.get(token_name_group(name, group))
    return name_index.get(name)


def run_token_batch_delete(
    *,
    base_url: str,
    batch_text: str,
    auth: dict[str, Any],
    dry_run: bool = True,
) -> BatchDeleteResult:
    rows = parse_token_name_group_rows(batch_text)
    if not rows:
        raise ValueError("没有可处理的批量数据")

    client = NewAPIClient(base_url)
    authenticate_client(client, auth)
    client.get_status()

    existing = client.list_all_tokens()
    index = build_existing_index(existing)
    name_index = build_name_index(existing)
    seen_pairs: set[tuple[str, str]] = set()
    seen_ids: set[int] = set()
    ids_to_delete: list[int] = []

    result = BatchDeleteResult(total=len(rows), dry_run=dry_run)

    for index_no, row in enumerate(rows, start=1):
        name = str(row.get("名称") or row.get("name") or "").strip()
        group = str(row.get("分组") or row.get("group") or "").strip()
        if not name:
            result.failed_count += 1
            result.items.append(
                {
                    "index": index_no,
                    "name": name or f"row-{index_no}",
                    "success": False,
                    "message": "令牌名不能为空",
                }
            )
            continue

        pair = token_name_group(name, group)
        if pair in seen_pairs:
            result.skipped_count += 1
            result.items.append(
                {
                    "index": index_no,
                    "name": name,
                    "success": True,
                    "skipped": True,
                    "message": "批量内重复，已跳过",
                }
            )
            continue
        seen_pairs.add(pair)

        matched = find_token_match(row, index, name_index)
        if not matched or matched.get("id") is None:
            result.skipped_count += 1
            result.items.append(
                {
                    "index": index_no,
                    "name": name,
                    "success": True,
                    "skipped": True,
                    "message": f"未找到匹配令牌（{name}{f' / {group}' if group else ''}）",
                }
            )
            continue

        token_id = int(matched["id"])
        if token_id in seen_ids:
            result.skipped_count += 1
            continue
        seen_ids.add(token_id)
        actual_group = str(matched.get("group") or group).strip()
        ids_to_delete.append(token_id)
        result.matched_count += 1
        result.items.append(
            {
                "index": index_no,
                "name": name,
                "group": actual_group,
                "success": True,
                "preview": dry_run,
                "target_id": token_id,
                "message": (
                    f"{'将删除' if dry_run else '已删除'}令牌 ID={token_id}（{name} / {actual_group or '—'}）"
                ),
            }
        )

    if dry_run or not ids_to_delete:
        return result

    try:
        result.deleted_count = client.delete_tokens_batch(ids_to_delete)
    except Exception as exc:  # noqa: BLE001
        result.failed_count += len(ids_to_delete)
        for item in result.items:
            if item.get("target_id"):
                item["success"] = False
                item["preview"] = False
                item["message"] = f"删除失败: {exc}"

    return result
