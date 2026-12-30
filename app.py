"""NA 自动配置工具 - 融合 Web 入口（智能提取 + 批量配置）。"""

from __future__ import annotations

import atexit
import importlib
import json
import re
import requests
import sys
import threading
import time
import uuid
import webbrowser
from contextlib import contextmanager
from datetime import datetime
from functools import wraps
from pathlib import Path
from types import FunctionType
from typing import Any
from urllib.parse import quote, urlparse

from flask import Flask, Response, g, jsonify, request, send_from_directory, stream_with_context

import na_logger
from webapp import platform_users
from webapp.identity import (
    FEATURE_AGENT,
    FEATURE_BATCH,
    FEATURE_DATA_SUMMARY,
    FEATURE_EXCEL_PREVIEW,
    FEATURE_OVERVIEW,
    FEATURE_PLATFORM,
    FEATURE_UPSTREAM,
    FEATURE_UPSTREAM_BILL,
    FEATURE_WORKSPACE,
    ROLE_SUPERADMIN,
    artifact_feature,
    init_identity,
)

NEW_DIR = Path(__file__).resolve().parent
AGENT_DIR = NEW_DIR / "agent"
BATCH_DIR = NEW_DIR / "batch"
STATIC_DIR = NEW_DIR / "static"
BATCH_STATIC = BATCH_DIR / "static"
AGENT_CONFIG = AGENT_DIR / "config.json"
BATCH_CONFIG = BATCH_DIR / "config.json"
ENV_DIR = NEW_DIR / "env"
ENV_SITES_FILE = ENV_DIR / "sites.json"
ENV_UPSTREAM_FILE = ENV_DIR / "upstream.json"
ENV_USERS_DIR = ENV_DIR / "users"
_LIB_LOCK = threading.RLock()
_ENV_WRITE_LOCK = threading.RLock()


class _LibModeGuard:
    """让同一种 lib（batch/agent）可被多用户并发执行，仅在 batch/agent 切换时互斥。"""

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.RLock())
        self._mode: str | None = None
        self._readers = {"batch": 0, "agent": 0}
        self._writer_thread: int | None = None
        self._local = threading.local()

    def _thread_counts(self) -> dict[str, int]:
        counts = getattr(self._local, "counts", None)
        if counts is None:
            counts = {}
            self._local.counts = counts
        return counts

    @contextmanager
    def shared(self, mode: str, ensure_fn=None):
        if mode not in {"batch", "agent"}:
            raise ValueError(f"未知 lib 模式：{mode}")
        me = threading.get_ident()
        counts = self._thread_counts()
        if counts.get(mode, 0) > 0:
            counts[mode] += 1
            try:
                yield
            finally:
                counts[mode] -= 1
                if counts[mode] == 0:
                    counts.pop(mode, None)
            return

        other = "agent" if mode == "batch" else "batch"
        if counts.get(other, 0) > 0:
            raise RuntimeError(f"不能在当前线程持有 {other} lib 时嵌套进入 {mode}")
        with self._cond:
            while self._writer_thread is not None and self._writer_thread != me:
                self._cond.wait()
            if self._mode != mode:
                while self._readers.get(other, 0) > 0:
                    self._cond.wait()
                self._switch_locked(mode, ensure_fn, me)
            self._readers[mode] = self._readers.get(mode, 0) + 1
            counts[mode] = 1

        try:
            yield
        finally:
            with self._cond:
                counts[mode] -= 1
                if counts[mode] == 0:
                    counts.pop(mode, None)
                self._readers[mode] -= 1
                if self._readers[mode] == 0:
                    self._cond.notify_all()

    def switch_to(self, mode: str, ensure_fn=None) -> None:
        """把当前进程 lib 切到指定模式；同模式或当前线程已持有同模式时直接返回。"""
        if mode not in {"batch", "agent"}:
            raise ValueError(f"未知 lib 模式：{mode}")
        me = threading.get_ident()
        counts = self._thread_counts()
        if counts.get(mode, 0) > 0:
            return
        other = "agent" if mode == "batch" else "batch"
        if counts.get(other, 0) > 0:
            raise RuntimeError(f"不能在当前线程持有 {other} lib 时嵌套切换到 {mode}")

        with self._cond:
            while self._writer_thread is not None and self._writer_thread != me:
                self._cond.wait()
            if self._mode == mode:
                return
            while self._readers.get(other, 0) > 0:
                self._cond.wait()
            self._switch_locked(mode, ensure_fn, me)

    def _switch_locked(self, mode: str, ensure_fn, me: int) -> None:
        if self._mode == mode:
            return
        self._writer_thread = me
        try:
            if ensure_fn is not None:
                ensure_fn()
            self._mode = mode
        finally:
            self._writer_thread = None
            self._cond.notify_all()


_LIB_MODE_GUARD = _LibModeGuard()


def _ensure_excel_dir() -> Path:
    return _ensure_user_excel_dir()


def _workspace_dir(user_id: int | None = None) -> Path:
    if user_id is None:
        user = IDENTITY.current_user()
        user_id = int(user.id) if user and getattr(user, "id", None) is not None else None
    if user_id is None:
        return NEW_DIR
    return NEW_DIR / "excel" / "users" / str(int(user_id))


def _current_user() -> Any:
    return IDENTITY.current_user()


def _current_user_id() -> int | None:
    try:
        user = _current_user()
    except RuntimeError:
        return None
    if user and getattr(user, "id", None) is not None:
        return int(user.id)
    return None


def _current_user_is_superadmin() -> bool:
    try:
        user = _current_user()
    except RuntimeError:
        return False
    return bool(user and getattr(user, "role", "") == ROLE_SUPERADMIN)


def _user_env_sites_path(user_id: int | None) -> Path | None:
    if user_id is None:
        return None
    return ENV_USERS_DIR / str(int(user_id)) / "sites.json"


def _user_env_upstream_path(user_id: int | None) -> Path | None:
    if user_id is None:
        return None
    return ENV_USERS_DIR / str(int(user_id)) / "upstream.json"


def _read_json_dict(path: Path | None) -> dict[str, Any]:
    if not path or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _merge_env_site_data(shared: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
    """共享站点为底座，用户站点按 key 覆盖；用户顺序优先。"""
    shared_data = shared if isinstance(shared, dict) else {}
    user_data = user if isinstance(user, dict) else {}
    merged = dict(shared_data)
    for key, value in user_data.items():
        merged[str(key)] = value
    return merged


def _env_site_scope_map(user_id: int | None = None) -> dict[str, str]:
    """返回当前可见站点 key 的来源：shared / user。"""
    user = user_id
    if user is None:
        user = _current_user_id()
    shared_data = _read_json_dict(ENV_SITES_FILE)
    user_data = _read_json_dict(_user_env_sites_path(user))
    scopes: dict[str, str] = {}
    for key in shared_data:
        if key.startswith("_"):
            continue
        scopes[str(key)] = "shared"
    for key in user_data:
        if key.startswith("_"):
            continue
        scopes[str(key)] = "user"
    return scopes


def _env_site_write_path(env_key: str | None = None) -> Path:
    """选择站点写入文件；普通用户写自己的目录，超管/无登录写共享文件。"""
    user_id = _current_user_id()
    if user_id is None or _current_user_is_superadmin():
        if user_id is None:
            return ENV_SITES_FILE
        if env_key:
            personal_path = _user_env_sites_path(user_id)
            personal = _read_json_dict(personal_path)
            shared = _read_json_dict(ENV_SITES_FILE)
            if env_key in personal and env_key not in shared:
                return personal_path
        return ENV_SITES_FILE

    personal_path = _user_env_sites_path(user_id)
    personal = _read_json_dict(personal_path)
    if env_key and env_key in personal:
        return personal_path
    if env_key and env_key in _read_json_dict(ENV_SITES_FILE):
        raise ValueError("共享站点由超管统一维护，当前用户不能修改或删除")
    return personal_path


def _load_env_site_data(path: Path | None = None) -> dict[str, Any]:
    """读取指定站点文件；未指定时返回当前可写文件的数据。"""
    target = path or _env_site_write_path()
    data = _read_json_dict(target)
    return data


def _write_env_site_data(data: dict[str, Any], path: Path | None = None) -> None:
    """写入站点文件，保留元数据并尽量按既有顺序排列。"""
    target = path or _env_site_write_path()
    if target is None:
        raise ValueError("缺少站点配置文件路径")
    target.parent.mkdir(parents=True, exist_ok=True)
    _ensure_batch()
    ordered: dict[str, Any] = {}
    for key, value in (data or {}).items():
        if str(key).startswith("_"):
            ordered[key] = value
    for key in BATCH["ordered_site_keys"](data):
        if key not in ordered:
            ordered[key] = data[key]
    for key, value in data.items():
        if key not in ordered:
            ordered[key] = value
    with target.open("w", encoding="utf-8") as f:
        json.dump(ordered, f, ensure_ascii=False, indent=2)
        f.write("\n")


def _load_env_sites_for(user_id: int | None) -> dict[str, Any]:
    """读取共享站点 + 指定用户站点，用户站点同 key 覆盖共享站点。"""
    _ensure_batch()
    shared_data = _read_json_dict(ENV_SITES_FILE)
    user_data = _read_json_dict(_user_env_sites_path(user_id))
    data = _merge_env_site_data(shared_data, user_data)

    sites: dict[str, Any] = {}
    available: list[str] = []
    for key in BATCH["ordered_site_keys"](data):
        site = _normalize_env_site(data.get(key))
        if site:
            sites[key] = site
            available.append(key)

    source = str(ENV_SITES_FILE.relative_to(NEW_DIR)).replace("\\", "/")
    user_path = _user_env_sites_path(user_id)
    if user_path is not None and user_path.exists():
        user_source = str(user_path.relative_to(NEW_DIR)).replace("\\", "/")
        source = f"{source} + {user_source}"
    return {
        "configured": bool(available),
        "sites": sites,
        "available": available,
        "source": source,
    }


def _ensure_user_excel_dir(user_id: int | None = None) -> Path:
    path = _workspace_dir(user_id) / "excel"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _resolve_user_excel_client_path(raw: str) -> Path:
    """把前端回传的文件路径解析为磁盘路径。

    页面续写只应发送文件名；为兼容旧页面，也接受相对项目根目录的展示路径，
    例如 `excel/users/12/excel/xxx.part.xlsx`。这里统一解析到当前用户的 Excel
    目录，避免再次拼接出 `excel/users/12/excel/excel/users/12/...`。
    """
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        raise ValueError("缺少文件路径")
    excel_dir = _ensure_excel_dir().resolve()
    if "/" not in text:
        path = (excel_dir / Path(text).name).resolve()
    else:
        path = (NEW_DIR / text).resolve()
    if path.parent != excel_dir:
        raise ValueError("文件须直接位于当前用户 Excel 目录")
    return path


def _store_excel_bytes(filename: str, data: bytes, *, user_id: int | None = None) -> Path:
    safe_name = Path(str(filename or "")).name
    if not safe_name:
        raise ValueError("Excel 文件名无效")
    path = _ensure_user_excel_dir(user_id) / safe_name
    path.write_bytes(data)
    return path


def _rel_to_root(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(NEW_DIR.resolve())).replace("\\", "/")
    except ValueError:
        return path.name


def _send_excel_attachment(path: Path, extra_headers: dict[str, str] | None = None):
    resp = send_from_directory(
        path.parent,
        path.name,
        as_attachment=True,
        download_name=path.name,
    )
    if extra_headers:
        for key, value in extra_headers.items():
            resp.headers[key] = value
    return resp


def _send_txt_attachment(content: str, filename: str):
    response = Response(content, content_type="text/plain; charset=utf-8")
    response.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
    return response


def _clear_lib_modules() -> None:
    for key in list(sys.modules):
        if key == "lib" or key.startswith("lib."):
            del sys.modules[key]


def _pin_lib_root(root: Path) -> None:
    """agent/batch 均有 lib 包名，须独占 sys.path[0] 避免 namespace 混用。"""
    _clear_lib_modules()
    for p in (str(AGENT_DIR), str(BATCH_DIR)):
        while p in sys.path:
            sys.path.remove(p)
    sys.path.insert(0, str(root))


def _load_batch_modules():
    with _LIB_LOCK:
        _pin_lib_root(BATCH_DIR)
        api_client = importlib.import_module("lib.api_client")
        agent_preflight = importlib.import_module("lib.agent_preflight")
        batch_processor = importlib.import_module("lib.batch_processor")
        channel_types = importlib.import_module("lib.channel_types")
        channel_batch_delete = importlib.import_module("lib.channel_batch_delete")
        channel_batch_status = importlib.import_module("lib.channel_batch_status")
        channel_batch_update = importlib.import_module("lib.channel_batch_update")
        channel_remark_sync = importlib.import_module("lib.channel_remark_sync")
        channel_balance_query = importlib.import_module("lib.channel_balance_query")
        channel_test = importlib.import_module("lib.channel_test")
        group_batch_processor = importlib.import_module("lib.group_batch_processor")
        group_batch_switch = importlib.import_module("lib.group_batch_switch")
        token_batch_delete = importlib.import_module("lib.token_batch_delete")
        token_batch_status = importlib.import_module("lib.token_batch_status")
        token_batch_update = importlib.import_module("lib.token_batch_update")
        token_batch_processor = importlib.import_module("lib.token_batch_processor")
        token_export = importlib.import_module("lib.token_export")
        agent_token_helper = importlib.import_module("lib.agent_token_helper")
        log_exporter = importlib.import_module("lib.log_exporter")
        url_utils = importlib.import_module("lib.url_utils")
        data_summary = importlib.import_module("lib.data_summary")
        data_summary_exporter = importlib.import_module("lib.data_summary_exporter")
        upstream_volc = importlib.import_module("lib.upstream_volc")
        upstream_azure = importlib.import_module("lib.upstream_azure")
        upstream_creation = importlib.import_module("lib.upstream_creation")
        upstream_exporter = importlib.import_module("lib.upstream_exporter")
        overview_exporter = importlib.import_module("lib.overview_exporter")
        overview_analyzer = importlib.import_module("lib.overview_analyzer")
        overview_batch_export = importlib.import_module("lib.overview_batch_export")
        totp = importlib.import_module("lib.totp")
        hygiene_policy = importlib.import_module("lib.hygiene_policy")
        artifacts = importlib.import_module("lib.artifacts")
        hygiene_actions = importlib.import_module("lib.hygiene_actions")
        azure_arm = importlib.import_module("lib.azure_arm")
        azure_billing = importlib.import_module("lib.azure_billing")
        volc_billing = importlib.import_module("lib.volc_billing")
        bill_combined = importlib.import_module("lib.bill_combined")
        volc_openapi = importlib.import_module("lib.volc_openapi")
        ark_token_usage = importlib.import_module("lib.ark_token_usage")
        env_clusters = importlib.import_module("lib.env_clusters")
        platform_info = importlib.import_module("lib.platform_info")
        modules = {
            "NewAPIClient": api_client.NewAPIClient,
            "authenticate_client": api_client.authenticate_client,
            "run_agent_preflight": agent_preflight.run_agent_preflight,
            "run_batch_create": batch_processor.run_batch_create,
            "run_channel_test": channel_test.run_channel_test,
            "get_channel_types": channel_types.get_channel_types,
            "run_channel_batch_delete": channel_batch_delete.run_channel_batch_delete,
            "run_channel_batch_update": channel_batch_update.run_channel_batch_update,
            "run_channel_remark_sync": channel_remark_sync.run_channel_remark_sync,
            "run_channel_batch_status": channel_batch_status.run_channel_batch_status,
            "run_channel_balance_query": channel_balance_query.run_channel_balance_query,
            "run_multi_site_channel_balance_query": channel_balance_query.run_multi_site_channel_balance_query,
            "export_channel_balance_xlsx": channel_balance_query.export_channel_balance_xlsx,
            "latest_balance_excel_path": channel_balance_query.latest_balance_excel_path,
            "list_site_groups": group_batch_processor.list_site_groups,
            "run_group_create": group_batch_processor.run_group_create,
            "run_group_delete": group_batch_processor.run_group_delete,
            "list_group_members": group_batch_switch.list_group_members,
            "run_group_switch": group_batch_switch.run_group_switch,
            "run_token_batch_delete": token_batch_delete.run_token_batch_delete,
            "run_token_batch_status": token_batch_status.run_token_batch_status,
            "run_token_batch_quota_update": token_batch_update.run_token_batch_quota_update,
            "fetch_channel_models": token_batch_processor.fetch_channel_models,
            "run_token_batch_create": token_batch_processor.run_token_batch_create,
            "export_all_tokens_text": token_export.export_all_tokens_text,
            "build_token_batch_text": agent_token_helper.build_token_batch_text,
            "run_logs_export": log_exporter.run_logs_export,
            "LogExportCancelled": log_exporter.LogExportCancelled,
            "coerce_verify_ssl": api_client.coerce_verify_ssl,
            "normalize_na_base_url": url_utils.normalize_na_base_url,
            "parse_summary_sites": data_summary.parse_sites,
            "inspect_summary_sites_auth": data_summary.inspect_summary_sites_auth,
            "login_site_auth": data_summary.login_site_auth,
            "session_cache_alive": api_client.session_cache_alive,
            "run_data_summary_collect": data_summary.run_data_summary_collect,
            "fill_missing_channel_keys": data_summary.fill_missing_channel_keys,
            "scan_channel_key_status": data_summary.scan_channel_key_status,
            "enrich_auth_totp": data_summary.enrich_auth_totp,
            "enrich_auth_from_env": data_summary.enrich_auth_from_env,
            "pick_totp_secret": totp.pick_totp_secret,
            "has_otp_source": totp.has_otp_source,
            "is_plain_otp_code": totp.is_plain_otp_code,
            "looks_like_totp_secret": totp.looks_like_totp_secret,
            "default_excel_path": data_summary_exporter.default_excel_path,
            "latest_excel_path": data_summary_exporter.latest_excel_path,
            "build_timestamped_path": data_summary_exporter.build_timestamped_path,
            "publish_staging_excel": data_summary_exporter.publish_staging_excel,
            "is_staging_excel": data_summary_exporter.is_staging_excel,
            "summary_workbook_stats": data_summary_exporter.workbook_summary,
            "EXCEL_STEM": data_summary.EXCEL_STEM,
            "ENVS": data_summary.ENVS,
            "test_volc_connection": upstream_volc.test_volc_connection,
            "collect_volc_upstream": upstream_volc.collect_volc_upstream,
            "find_real_token_reference": upstream_volc.find_real_token_reference,
            "load_real_tokens_by_deploy_id": upstream_volc.load_real_tokens_by_deploy_id,
            "UPSTREAM_HEADERS": upstream_volc.UPSTREAM_HEADERS,
            "AZURE_HEADERS": upstream_azure.AZURE_HEADERS,
            "test_azure_connection": upstream_azure.test_azure_connection,
            "collect_azure_upstream": upstream_azure.collect_azure_upstream,
            "upstream_create_list_projects": upstream_creation.list_projects,
            "upstream_create_project": upstream_creation.create_project,
            "upstream_update_project": upstream_creation.update_project,
            "upstream_delete_project": upstream_creation.delete_project,
            "upstream_list_models": upstream_creation.list_foundation_models,
            "upstream_list_enabled_models": upstream_creation.list_enabled_models,
            "upstream_list_model_versions": upstream_creation.list_foundation_model_versions,
            "upstream_list_endpoints": upstream_creation.list_endpoints,
            "upstream_list_deployed_models": upstream_creation.list_deployed_models,
            "upstream_list_api_keys": upstream_creation.list_api_keys,
            "upstream_get_raw_api_key": upstream_creation.get_raw_api_key,
            "upstream_create_api_key": upstream_creation.create_api_key,
            "upstream_update_api_key": upstream_creation.update_api_key,
            "upstream_set_api_key_disabled": upstream_creation.set_api_key_disabled,
            "upstream_delete_api_key": upstream_creation.delete_api_key,
            "upstream_create_endpoint": upstream_creation.create_endpoint,
            "upstream_update_endpoint": upstream_creation.update_endpoint,
            "upstream_stop_endpoint": upstream_creation.stop_endpoint,
            "upstream_start_endpoint": upstream_creation.start_endpoint,
            "upstream_delete_endpoint": upstream_creation.delete_endpoint,
            "upstream_rolling_update_all_endpoints": upstream_creation.rolling_update_all_endpoints,
            "build_upstream_path": upstream_exporter.build_upstream_path,
            "latest_upstream_excel_path": upstream_exporter.latest_upstream_excel_path,
            "save_upstream_workbook": upstream_exporter.save_upstream_workbook,
            "upstream_workbook_stats": upstream_exporter.upstream_workbook_stats,
            "UPSTREAM_EXCEL_STEM": upstream_exporter.UPSTREAM_EXCEL_STEM,
            "SHEET_VOLC": upstream_exporter.SHEET_VOLC,
            "build_azure_upstream_path": upstream_exporter.build_azure_upstream_path,
            "latest_azure_upstream_excel_path": upstream_exporter.latest_azure_upstream_excel_path,
            "UPSTREAM_AZURE_STEM": upstream_exporter.UPSTREAM_AZURE_STEM,
            "SHEET_AZURE": upstream_exporter.SHEET_AZURE,
            "build_combined_upstream_path": upstream_exporter.build_combined_upstream_path,
            "latest_combined_upstream_excel_path": upstream_exporter.latest_combined_upstream_excel_path,
            "save_combined_upstream_workbook": upstream_exporter.save_combined_upstream_workbook,
            "UPSTREAM_COMBINED_STEM": upstream_exporter.UPSTREAM_COMBINED_STEM,
            "build_overview_path": overview_exporter.build_overview_path,
            "latest_overview_excel_path": overview_exporter.latest_overview_excel_path,
            "save_overview_workbook": overview_exporter.save_overview_workbook,
            "overview_workbook_stats": overview_exporter.overview_workbook_stats,
            "resolve_gateway_source": overview_exporter.resolve_gateway_source,
            "resolve_volc_rows": overview_exporter.resolve_volc_rows,
            "resolve_azure_rows": overview_exporter.resolve_azure_rows,
            "describe_overview_sources": overview_exporter.describe_overview_sources,
            "refresh_overview_index": overview_exporter.refresh_overview_index,
            "run_overview_analysis": overview_analyzer.run_overview_analysis,
            "latest_analysis_excel_path": overview_analyzer.latest_analysis_excel_path,
            "latest_balance_excel_for_analysis": overview_analyzer.latest_balance_excel_for_analysis,
            "analysis_workbook_stats": overview_analyzer.analysis_workbook_stats,
            "ANALYSIS_STEM": overview_analyzer.ANALYSIS_STEM,
            "OVERVIEW_STEM": overview_exporter.OVERVIEW_STEM,
            "SHEET_INDEX": overview_exporter.SHEET_INDEX,
            "build_overview_batch_export": overview_batch_export.build_overview_batch_export,
            "build_batch_export_filename": overview_batch_export.build_batch_export_filename,
            "load_policy": hygiene_policy.load_policy,
            "save_policy": hygiene_policy.save_policy,
            "policy_summary_text": hygiene_policy.policy_summary_text,
            "list_artifacts": artifacts.list_artifacts,
            "latest_artifacts_bundle": artifacts.latest_artifacts_bundle,
            "artifact_kind_for_filename": artifacts.artifact_kind_for_filename,
            "resolve_excel_path": artifacts.resolve_excel_path,
            "list_summary_excel_files": data_summary_exporter.list_summary_excel_files,
            "load_analysis_payload": hygiene_actions.load_analysis_payload,
            "select_actions": hygiene_actions.select_actions,
            "select_enable_actions": hygiene_actions.select_enable_actions,
            "preview_disable_from_actions": hygiene_actions.preview_disable_from_actions,
            "preview_enable_from_actions": hygiene_actions.preview_enable_from_actions,
            "mark_actions_done": hygiene_actions.mark_actions_done,
            "mark_actions_enabled": hygiene_actions.mark_actions_enabled,
            "filename_timestamp": data_summary_exporter.filename_timestamp,
            "run_volc_bill_export": volc_billing.run_volc_bill_export,
            "collect_volc_bills": volc_billing.collect_volc_bills,
            "latest_bill_excel_path": volc_billing.latest_bill_excel_path,
            "bill_workbook_stats": volc_billing.bill_workbook_stats,
            "BILL_EXCEL_STEM": volc_billing.EXCEL_STEM,
            "SHEET_BILL_DAY": volc_billing.SHEET_DAY,
            "default_bill_period": volc_billing.default_bill_period,
            "parse_bill_period": volc_billing.parse_bill_period,
            "bill_periods_from_payload": volc_billing.bill_periods_from_payload,
            "excel_cost_headers": volc_billing.excel_cost_headers,
            "VOLC_BILL_HEADERS": volc_billing.DAY_HEADERS,
            "VolcOpenAPIError": volc_openapi.VolcOpenAPIError,
            "run_ark_token_usage": ark_token_usage.run_query,
            "ark_token_usage_csv": ark_token_usage.csv_bytes,
            "AzureARMError": azure_arm.AzureARMError,
            "run_azure_bill_export": azure_billing.run_azure_bill_export,
            "collect_azure_bills": azure_billing.collect_azure_bills,
            "latest_azure_bill_excel_path": azure_billing.latest_azure_bill_excel_path,
            "azure_bill_workbook_stats": azure_billing.azure_bill_workbook_stats,
            "AZURE_BILL_EXCEL_STEM": azure_billing.EXCEL_STEM,
            "AZURE_BILL_HEADERS": azure_billing.DAY_HEADERS,
            "build_combined_bill_path": bill_combined.build_combined_bill_path,
            "latest_combined_bill_excel_path": bill_combined.latest_combined_bill_excel_path,
            "save_combined_bill_workbook": bill_combined.save_combined_bill_workbook,
            "combined_bill_workbook_stats": bill_combined.combined_bill_workbook_stats,
            "BILL_COMBINED_STEM": bill_combined.COMBINED_STEM,
            "SHEET_BILL_VOLC_DAY": bill_combined.SHEET_VOLC_DAY,
            "SHEET_BILL_VOLC_MONTH": bill_combined.SHEET_VOLC_MONTH,
            "SHEET_BILL_AZURE_DAY": bill_combined.SHEET_AZURE_DAY,
            "SHEET_BILL_AZURE_MONTH": bill_combined.SHEET_AZURE_MONTH,
            "cluster_label": env_clusters.cluster_label,
            "public_host": env_clusters.public_host,
            "ordered_site_keys": env_clusters.ordered_site_keys,
            "platform_connected_client": platform_info.connected_client,
            "platform_probe_capabilities": platform_info.probe_capabilities,
            "platform_list_channels": platform_info.list_channels,
            "platform_list_groups": platform_info.list_groups,
            "platform_get_channel": platform_info.get_channel,
            "platform_update_channel": platform_info.update_channel,
            "platform_test_channel": platform_info.test_channel,
            "platform_set_channel_backup_url": platform_info.set_channel_backup_url,
            "platform_switch_channel_endpoint": platform_info.switch_channel_endpoint,
            "platform_update_channel_status": platform_info.update_channel_status,
            "platform_list_tokens": platform_info.list_tokens,
            "platform_get_token": platform_info.get_token,
            "platform_update_token": platform_info.update_token,
            "platform_update_token_status": platform_info.update_token_status,
            "platform_set_token_unlimited": platform_info.set_token_unlimited,
            "platform_delete_channel": platform_info.delete_channel,
            "platform_delete_token": platform_info.delete_token,
        }

        def _bound_batch_callable(name: str, value: Any):
            if not isinstance(value, FunctionType):
                return value

            @wraps(value)
            def _call(*args, **kwargs):
                with _LIB_MODE_GUARD.shared("batch", ensure_fn=_ensure_batch_loaded):
                    return value(*args, **kwargs)

            return _call

        return {name: _bound_batch_callable(name, value) for name, value in modules.items()}


def _reload_batch_modules():
    """agent 与 batch 共用 lib 包名，加载 agent 后会清掉 batch 的 lib；数据汇总等需重新加载。"""
    global BATCH
    BATCH = _load_batch_modules()
    return BATCH


def _lib_is_batch() -> bool:
    lib = sys.modules.get("lib")
    lib_file = getattr(lib, "__file__", None)
    if not lib_file:
        return False
    try:
        return Path(lib_file).resolve().parent == (BATCH_DIR / "lib").resolve()
    except OSError:
        return False


def _lib_is_agent() -> bool:
    lib = sys.modules.get("lib")
    lib_file = getattr(lib, "__file__", None)
    if not lib_file:
        return False
    try:
        return Path(lib_file).resolve().parent == (AGENT_DIR / "lib").resolve()
    except OSError:
        return False


def _ensure_batch_loaded() -> None:
    """仅在确认当前不是 batch lib 时重新载入 batch 模块。"""
    with _LIB_LOCK:
        if not _lib_is_batch():
            _reload_batch_modules()


def _ensure_agent_loaded() -> None:
    """仅在确认当前不是 agent lib 时重新载入 agent 提取模块。"""
    with _LIB_LOCK:
        if not _lib_is_agent():
            _reload_agent_modules()


def _ensure_batch():
    """首页会请求 /api/llm-presets（切到 agent/lib），之后批量接口的延迟 import 会失败。"""
    _LIB_MODE_GUARD.switch_to("batch", ensure_fn=_ensure_batch_loaded)
    return BATCH


def _prepare_agent():
    """把 lib 切到 agent，并确保智能提取模块已重新加载。"""
    _LIB_MODE_GUARD.switch_to("agent", ensure_fn=_ensure_agent_loaded)


def _batch_parse_sites(raw_sites: list[dict[str, Any]]) -> list[Any]:
    """用当前登录用户解析站点，自动从共享/个人 env 补齐凭据。"""
    _ensure_batch()
    return BATCH["parse_summary_sites"](raw_sites or [], user_id=_current_user_id())


def _user_facing_error(exc: BaseException) -> str:
    """把内部异常转成页面可执行的中文故障说明。"""
    text = str(exc).strip() or type(exc).__name__
    missing = str(getattr(exc, "name", "") or "")
    combined = f"{missing} {text}"
    if isinstance(exc, (ModuleNotFoundError, ImportError)) or "No module named" in text:
        if "lib." in combined or "lib'" in combined or "lib\"" in combined:
            return (
                f"批量配置模块未就绪（{text}）。"
                "首页加载 LLM 预设或智能提取会切到另一套 lib，导致找不到 batch 模块"
                "（例如 lib.rate_budget）。请关闭本页后重新运行 run.bat，再用当前代码重试。"
            )
        return f"依赖缺失（{text}）。请确认已安装项目依赖，并重启 run.bat。"
    if (
        "CERTIFICATE_VERIFY_FAILED" in combined
        or "SSLCertVerificationError" in combined
        or "Hostname mismatch" in combined
        or "certificate is not valid for" in combined
    ):
        return (
            "HTTPS 证书校验失败：站点证书域名与填写的地址不一致"
            "（证书不是签发给当前主机名）。"
            "若这是公司内网网关，请在左侧连接配置勾选「跳过 SSL 证书校验」后重试。"
        )
    return text


def _load_agent_extractor():
    with _LIB_LOCK:
        _pin_lib_root(AGENT_DIR)
        channel_extractor = importlib.import_module("lib.channel_extractor")
        value = channel_extractor.extract_channels

        @wraps(value)
        def _extract_channels(*args, **kwargs):
            with _LIB_MODE_GUARD.shared("agent", ensure_fn=_ensure_agent_loaded):
                return value(*args, **kwargs)

        return _extract_channels


def _load_agent_token_extractor():
    with _LIB_LOCK:
        _pin_lib_root(AGENT_DIR)
        token_extractor = importlib.import_module("lib.token_extractor")
        value = token_extractor.extract_tokens

        @wraps(value)
        def _extract_tokens(*args, **kwargs):
            with _LIB_MODE_GUARD.shared("agent", ensure_fn=_ensure_agent_loaded):
                return value(*args, **kwargs)

        return _extract_tokens


def _reload_agent_modules():
    """batch 与 agent 共用 lib 包名，互相加载后需重新加载 agent 模块。"""
    global extract_channels, extract_tokens
    extract_channels = _load_agent_extractor()
    extract_tokens = _load_agent_token_extractor()
    return extract_channels


BATCH = _load_batch_modules()
extract_channels = _load_agent_extractor()
extract_tokens = _load_agent_token_extractor()
_reload_batch_modules()

app = Flask(__name__, static_folder=None, static_url_path=None)
IDENTITY = init_identity(app, NEW_DIR)

_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "frame-src 'self'; "
    "frame-ancestors 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "worker-src 'self' blob:"
)


@app.after_request
def _security_response_headers(response: Response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Content-Security-Policy"] = _CONTENT_SECURITY_POLICY
    if (request.path or "").startswith("/api/") or response.mimetype == "text/html":
        response.headers["Cache-Control"] = "no-store"
    return response


def _request_client_ip() -> str:
    forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return forwarded or (request.remote_addr or "-")


@app.before_request
def _na_log_before_request():
    g._na_log_t0 = time.perf_counter()
    path = request.path or ""
    if not path.startswith("/api/"):
        return None
    body_summary = ""
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        raw = request.get_json(silent=True)
        if raw is not None:
            body_summary = na_logger.dumps_safe(raw, max_len=2500)
        elif request.data:
            body_summary = na_logger.dumps_safe(request.data[:500].decode("utf-8", errors="replace"))
    na_logger.info(
        f"API 请求 → {request.method} {path} | client={_request_client_ip()}"
        + (f" | body={body_summary}" if body_summary else "")
    )
    return None


@app.after_request
def _na_log_after_request(response: Response):
    path = request.path or ""
    if not path.startswith("/api/"):
        return response

    elapsed_ms = (time.perf_counter() - float(getattr(g, "_na_log_t0", time.perf_counter()))) * 1000.0
    status = int(response.status_code)
    ctype = (response.mimetype or "").lower()
    detail = f"HTTP {status} | {elapsed_ms:.1f}ms"

    # SSE / 流式：不读完整 body
    if "text/event-stream" in ctype or path.endswith("/events"):
        na_logger.info(f"API 响应 ← {request.method} {path} | {detail} | stream=SSE")
        return response

    body_text = ""
    try:
        if "json" in ctype or path.startswith("/api/"):
            raw = response.get_data(as_text=True)
            if raw:
                try:
                    parsed = json.loads(raw)
                    detail = f"{detail} | {na_logger.summarize_api_result(parsed)}"
                    # 逐条 warning / fail 再落一行，便于审查
                    data = parsed.get("data") if isinstance(parsed, dict) else None
                    items = None
                    if isinstance(data, dict):
                        items = data.get("items") or data.get("results")
                    if isinstance(items, list):
                        for item in items:
                            if not isinstance(item, dict):
                                continue
                            if item.get("success") is False:
                                na_logger.fail(
                                    f"操作明细 FAIL | {path} | "
                                    f"#{item.get('index', '?')} {item.get('name') or item.get('id')}: "
                                    f"{item.get('message') or item.get('error') or ''}"
                                )
                            elif item.get("warning") or item.get("skipped") or str(item.get("status", "")).lower() in {
                                "skip",
                                "warn",
                                "warning",
                            }:
                                na_logger.warn(
                                    f"操作明细 WARN | {path} | "
                                    f"#{item.get('index', '?')} {item.get('name') or item.get('id')}: "
                                    f"{item.get('message') or item.get('warning') or ''}"
                                )
                    success = parsed.get("success") if isinstance(parsed, dict) else None
                    if success is False or status >= 400:
                        na_logger.fail(f"API 响应 ← {request.method} {path} | {detail}")
                        return response
                    if success is True:
                        na_logger.ok(f"API 响应 ← {request.method} {path} | {detail}")
                        return response
                except json.JSONDecodeError:
                    body_text = raw[:500]
    except Exception as exc:  # noqa: BLE001
        na_logger.warn(f"API 响应日志解析失败 | {path} | {exc}")

    if status >= 400:
        na_logger.fail(f"API 响应 ← {request.method} {path} | {detail}" + (f" | body={body_text}" if body_text else ""))
    elif status >= 300:
        na_logger.warn(f"API 响应 ← {request.method} {path} | {detail}")
    else:
        na_logger.info(f"API 响应 ← {request.method} {path} | {detail}" + (f" | body={body_text}" if body_text else ""))
    return response


@app.teardown_request
def _na_log_teardown_request(exc: BaseException | None):
    if exc is None:
        return
    path = getattr(request, "path", "") or ""
    if path.startswith("/api/"):
        na_logger.error(f"API 未捕获异常 | {request.method} {path} | {type(exc).__name__}: {exc}")


@app.get("/")
def index():
    # 根页面是已登录用户的导航容器；具体功能由菜单、iframe 与 API 三层授权。
    blocked = IDENTITY.page_guard()
    if blocked:
        return blocked
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/favicon.ico")
def favicon_ico():
    return send_from_directory(STATIC_DIR, "favicon.svg", mimetype="image/svg+xml")


@app.get("/static/<path:filename>")
def static_files(filename: str):
    guarded_pages = {
        "batch_ui.html": FEATURE_BATCH,
        "platform_ui.html": FEATURE_PLATFORM,
        "summary_ui.html": FEATURE_DATA_SUMMARY,
        "agent_ui.html": FEATURE_AGENT,
        "upstream_ui.html": FEATURE_UPSTREAM,
        "overview_ui.html": FEATURE_OVERVIEW,
        "excel_preview_ui.html": FEATURE_EXCEL_PREVIEW,
        "bill_ui.html": FEATURE_UPSTREAM_BILL,
        "platform-dashboard/platform-dashboard.html": FEATURE_PLATFORM,
        "platform-users/platform-users.html": FEATURE_PLATFORM,
    }
    feature = guarded_pages.get(filename)
    if feature:
        blocked = IDENTITY.page_guard(feature)
        if blocked:
            return blocked
    if filename in {
        "platform-edit/platform-edit.html",
        "platform-dashboard/platform-dashboard.html",
        "platform-users/platform-users.html",
    }:
        response = send_from_directory(STATIC_DIR, filename)
        response.headers["Cache-Control"] = "no-store"
        return response
    if filename == "batch_ui.html":
        return send_from_directory(BATCH_STATIC, "index.html")
    if filename == "platform_ui.html":
        return send_from_directory(STATIC_DIR, "platform_ui.html")
    if filename == "summary_ui.html":
        return send_from_directory(STATIC_DIR, "summary_ui.html")
    if filename == "agent_ui.html":
        return send_from_directory(STATIC_DIR, "agent_ui.html")
    if filename == "upstream_ui.html":
        return send_from_directory(STATIC_DIR, "upstream_ui.html")
    if filename == "overview_ui.html":
        return send_from_directory(STATIC_DIR, "overview_ui.html")
    if filename == "excel_preview_ui.html":
        return send_from_directory(STATIC_DIR, "excel_preview_ui.html")
    if filename == "bill_ui.html":
        return send_from_directory(STATIC_DIR, "bill_ui.html")
    for folder in (STATIC_DIR, BATCH_STATIC):
        if (folder / filename).is_file():
            return send_from_directory(folder, filename)
    return jsonify({"success": False, "message": "文件不存在"}), 404


@app.get("/healthz")
def healthz():
    """容器存活探针：不访问外部上游，避免错误重启。"""
    return jsonify({"status": "ok"})


@app.get("/readyz")
def readyz():
    """容器就绪探针：确认账户数据库可连接。"""
    try:
        with IDENTITY.store.engine.connect() as connection:
            connection.exec_driver_sql("SELECT 1")
        return jsonify({"status": "ready"})
    except Exception as exc:  # noqa: BLE001
        na_logger.error(f"就绪探针失败 | {type(exc).__name__}: {exc}")
        return jsonify({"status": "not_ready"}), 503


def _load_llm_config() -> dict:
    if not AGENT_CONFIG.exists():
        return {}
    try:
        with AGENT_CONFIG.open(encoding="utf-8") as f:
            data = json.load(f)
        return {
            "api_base": data.get("llm_api_base", ""),
            "api_key": data.get("llm_api_key", ""),
            "model": data.get("llm_model", "gpt-4o-mini"),
            "provider": data.get("llm_provider", ""),
            "timeout": data.get("llm_timeout", 60),
        }
    except (json.JSONDecodeError, OSError):
        return {}


def _public_llm_config(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "api_base": str(data.get("api_base") or ""),
        "model": str(data.get("model") or "gpt-4o-mini"),
        "provider": str(data.get("provider") or ""),
        "timeout": data.get("timeout", 60),
        "has_api_key": bool(data.get("api_key")),
    }


def _load_batch_config() -> dict:
    if not BATCH_CONFIG.exists():
        return {}
    try:
        with BATCH_CONFIG.open(encoding="utf-8") as f:
            data = json.load(f)
        return {
            "base_url": BATCH["normalize_na_base_url"](str(data.get("base_url") or "").strip()),
            "username": str(data.get("username") or "").strip(),
            "password": data.get("password") or "",
            "access_token": str(data.get("access_token") or "").strip(),
            "user_id": data.get("user_id"),
            "default_key": str(data.get("default_key") or "").strip(),
            "verify_ssl": data.get("verify_ssl"),
        }
    except (json.JSONDecodeError, OSError):
        return {}


def _public_connection_config(data: dict[str, Any]) -> dict[str, Any]:
    has_password = bool(data.get("password"))
    has_access_token = bool(data.get("access_token"))
    username = str(data.get("username") or "").strip()
    configured_mode = str(data.get("auth_mode") or "").strip().lower()
    if configured_mode in {"token", "access_token"}:
        auth_mode = "token"
    elif configured_mode == "password":
        auth_mode = "password"
    else:
        auth_mode = "token" if has_access_token and not username and not has_password else "password"
    public = {
        "base_url": str(data.get("base_url") or ""),
        "username": username,
        "user_id": data.get("user_id"),
        "label": str(data.get("label") or ""),
        "auth_mode": auth_mode,
        "has_password": has_password,
        "has_access_token": has_access_token,
        "has_default_key": bool(data.get("default_key")),
        "has_totp_secret": bool(data.get("has_totp_secret") or data.get("totp_secret") or data.get("otp_secret")),
    }
    if data.get("verify_ssl") is not None:
        public["verify_ssl"] = bool(data.get("verify_ssl"))
    return public


@app.get("/api/batch-config")
def batch_config():
    data = _load_batch_config()
    return jsonify(
        {
            "success": True,
            "source": "file" if data else "none",
            "data": _public_connection_config(data),
        }
    )


def _normalize_env_site(raw: Any) -> dict[str, Any] | None:
    """单环境站点：至少要有 base_url 才视为已配置。"""
    if not isinstance(raw, dict):
        return None
    base_url = BATCH["normalize_na_base_url"](str(raw.get("base_url") or "").strip())
    if not base_url:
        return None
    site: dict[str, Any] = {
        "base_url": base_url,
        "username": str(raw.get("username") or "").strip(),
        "label": str(raw.get("label") or "").strip(),
        "password": raw.get("password") if raw.get("password") is not None else "",
        "default_key": str(raw.get("default_key") or "").strip(),
        "access_token": str(raw.get("access_token") or "").strip(),
        "user_id": raw.get("user_id"),
    }
    if site["access_token"] and not site["username"] and not site["password"]:
        site["auth_mode"] = "token"
    else:
        site["auth_mode"] = "password"
    if BATCH["pick_totp_secret"](raw.get("otp_code"), mapping=raw):
        site["has_totp_secret"] = True
    return site


def _load_env_sites() -> dict[str, Any]:
    """读取当前用户的站点：共享 env/sites.json + 用户独立 env/users/<id>/sites.json。"""
    return _load_env_sites_for(_current_user_id())


def _new_site_key(label: str, base_url: str, existing_data: dict[str, Any]) -> str:
    """为页内新增站点生成稳定的路由 key。"""
    host = ""
    try:
        host = urlparse(str(base_url or "")).netloc.lower()
    except Exception:  # noqa: BLE001
        host = ""
    candidate = re.sub(r"[^a-z0-9-]+", "-", str(label or "").strip().lower()).strip("-")
    if not candidate:
        candidate = re.sub(r"[^a-z0-9-]+", "-", host).strip("-")
    if not candidate:
        candidate = f"site-{int(time.time())}"
    candidate = candidate[:48].strip("-") or "site"
    candidate = re.sub(r"-+$", "", candidate) or "site"
    key = candidate
    suffix = 2
    while key in existing_data:
        key = f"{candidate}-{suffix}"
        suffix += 1
    return key


def _create_env_site_config(body: dict[str, Any]) -> dict[str, Any]:
    """从 NA 信息页新增自定义站点；普通用户写入自己的 env 目录。"""
    if not isinstance(body, dict):
        raise ValueError("请填写站点连接配置")

    label = str(body.get("label") or "").strip()
    base_url = BATCH["normalize_na_base_url"](str(body.get("base_url") or "").strip())
    if not base_url:
        raise ValueError("请填写登录网址")
    username = str(body.get("username") or "").strip()
    if not username:
        raise ValueError("请填写账号")

    password = str(body.get("password") or "")
    if not password:
        raise ValueError("请填写密码")

    user_totp_raw = str(body.get("totp_secret") or body.get("totp") or "").strip()
    totp_secret = BATCH["pick_totp_secret"](user_totp_raw) if user_totp_raw else ""
    if user_totp_raw and not totp_secret:
        raise ValueError("仅支持 TOTP 原始密钥或 otpauth:// 链接")

    with _ENV_WRITE_LOCK:
        _ensure_batch()
        user = _current_user()
        user_id = int(user.id) if user and getattr(user, "id", None) is not None else None
        write_path = _env_site_write_path()
        data = _read_json_dict(write_path)
        visible_keys = set((_load_env_sites_for(user_id).get("sites") or {}).keys())
        env_key = _new_site_key(label, base_url, {key: None for key in visible_keys})
        raw_site = {
            "label": label or env_key.upper(),
            "base_url": base_url,
            "username": username,
            "password": password,
        }
        if totp_secret:
            raw_site["totp_secret"] = totp_secret
        data[env_key] = raw_site
        if user_id is not None and write_path == _user_env_sites_path(user_id):
            data.setdefault("_owner_user_id", user_id)
            data.setdefault("_owner_username", getattr(user, "username", "") or "")
        _write_env_site_data(data, path=write_path)

    site = _normalize_env_site(raw_site) or {}
    return {
        "env": env_key,
        "label": raw_site["label"],
        "base_url": base_url,
        "username": username,
        "has_password": bool(password),
        "has_totp_secret": bool(site.get("has_totp_secret")),
    }


def _update_env_site_config(env_key: str, body: dict[str, Any]) -> dict[str, Any]:
    """编辑当前用户可写的站点；只覆盖本次修改的字段。"""
    env_key = str(env_key or "").strip()
    if not isinstance(body, dict):
        raise ValueError("请填写站点连接配置")

    with _ENV_WRITE_LOCK:
        _ensure_batch()
        write_path = _env_site_write_path(env_key)
        data = _read_json_dict(write_path)
        raw_site = data.get(env_key)
        if not isinstance(raw_site, dict):
            raise ValueError("站点不存在或未配置")

        label = str(body.get("label") or "").strip() or env_key.upper()
        base_url = BATCH["normalize_na_base_url"](str(body.get("base_url") or "").strip())
        if not base_url:
            raise ValueError("请填写登录网址")
        username = str(body.get("username") or "").strip()
        if not username:
            raise ValueError("请填写账号")

        password = str(body.get("password") or "").strip()
        if not password:
            password = str(raw_site.get("password") or "")
        if not password:
            raise ValueError("请填写密码")

        user_totp_raw = str(body.get("totp_secret") or body.get("totp") or "").strip()
        totp_secret = BATCH["pick_totp_secret"](user_totp_raw) if user_totp_raw else ""
        if user_totp_raw and not totp_secret:
            raise ValueError("仅支持 TOTP 原始密钥或 otpauth:// 链接")

        raw_site["label"] = label
        raw_site["base_url"] = base_url
        raw_site["username"] = username
        raw_site["password"] = password
        if totp_secret:
            raw_site["totp_secret"] = totp_secret
            raw_site.pop("otp_code", None)
        data[env_key] = raw_site
        user = _current_user()
        user_id = int(user.id) if user and getattr(user, "id", None) is not None else None
        if user_id is not None and write_path == _user_env_sites_path(user_id):
            data.setdefault("_owner_user_id", user_id)
            data.setdefault("_owner_username", getattr(user, "username", "") or "")
        _write_env_site_data(data, path=write_path)

    normalized = _normalize_env_site(raw_site) or {}
    return {
        "env": env_key,
        "label": label,
        "base_url": base_url,
        "username": username,
        "has_password": bool(password),
        "has_totp_secret": bool(normalized.get("has_totp_secret")),
    }


def _delete_env_site_config(env_key: str) -> dict[str, Any]:
    """删除当前用户可写的指定站点。"""
    env_key = str(env_key or "").strip()
    with _ENV_WRITE_LOCK:
        write_path = _env_site_write_path(env_key)
        data = _read_json_dict(write_path)
        raw_site = data.get(env_key)
        if not isinstance(raw_site, dict):
            raise ValueError("站点不存在")
        data.pop(env_key, None)
        _write_env_site_data(data, path=write_path)
    return {"env": env_key, "label": str(raw_site.get("label") or env_key.upper())}


def _set_env_site_order(raw_envs: Any) -> list[str]:
    """保存当前用户的站点顺序，并要求顺序与当前可见站点完全一致。"""
    if not isinstance(raw_envs, list):
        raise ValueError("请提交站点顺序数组")
    with _ENV_WRITE_LOCK:
        _ensure_batch()
        write_path = _env_site_write_path()
        data = _read_json_dict(write_path)
        current = (_load_env_sites().get("available") or [])
        if not current:
            raise ValueError("暂无已配置站点，无法排序")

        ordered_envs: list[str] = []
        for raw in raw_envs:
            env = str(raw or "").strip().lower()
            if env and env not in ordered_envs:
                ordered_envs.append(env)
        if len(ordered_envs) != len(current) or set(ordered_envs) != set(current):
            raise ValueError("排序列表必须包含当前全部站点，且不能重复")
        data["_site_order"] = ordered_envs
        user = _current_user()
        user_id = int(user.id) if user and getattr(user, "id", None) is not None else None
        if user_id is not None and write_path == _user_env_sites_path(user_id):
            data.setdefault("_owner_user_id", user_id)
            data.setdefault("_owner_username", getattr(user, "username", "") or "")
        _write_env_site_data(data, path=write_path)
        return ordered_envs


def _overview_preferences_path() -> Path:
    user = IDENTITY.current_user()
    user_id = int(user.id) if user and getattr(user, "id", None) is not None else None
    if user_id is None:
        return NEW_DIR / "config" / "preferences" / "default" / "overview.json"
    return NEW_DIR / "config" / "preferences" / "users" / str(user_id) / "overview.json"


def _load_overview_preferences() -> dict[str, Any]:
    path = _overview_preferences_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_overview_preferences(prefs: dict[str, Any]) -> None:
    path = _overview_preferences_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(prefs, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _overview_preferences_payload() -> dict[str, Any]:
    configured_envs = [str(item.get("env") or "").strip().lower() for item in _env_site_payloads()]
    configured_envs = [env for env in configured_envs if env]
    prefs = _load_overview_preferences()
    has_saved = isinstance(prefs.get("selected_envs"), list)
    saved_envs = [str(item or "").strip().lower() for item in (prefs.get("selected_envs") or [])]
    selected_envs = [env for env in saved_envs if env in configured_envs]
    if not has_saved:
        selected_envs = configured_envs
    return {
        "selected_envs": selected_envs,
        "has_saved": has_saved,
        "all_envs": configured_envs,
    }


def _excel_preview_policy_path() -> Path:
    user = IDENTITY.current_user()
    user_id = int(user.id) if user and getattr(user, "id", None) is not None else None
    if user_id is None:
        return NEW_DIR / "config" / "preferences" / "default" / "excel_preview.json"
    return NEW_DIR / "config" / "preferences" / "users" / str(user_id) / "excel_preview.json"


def _load_excel_preview_policy() -> dict[str, Any]:
    path = _excel_preview_policy_path()
    defaults: dict[str, Any] = {
        "enabled": False,
        "auto_cleanup": False,
        "retention_days": 30,
        "last_cleanup_at": "",
    }
    if not path.exists():
        return defaults
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return defaults
    if not isinstance(data, dict):
        return defaults
    for key, value in defaults.items():
        if key in data:
            defaults[key] = data[key]
    try:
        defaults["retention_days"] = max(0, int(defaults["retention_days"] or 0))
    except (TypeError, ValueError):
        defaults["retention_days"] = 30
    defaults["enabled"] = bool(defaults.get("enabled"))
    defaults["auto_cleanup"] = bool(defaults.get("auto_cleanup"))
    defaults["last_cleanup_at"] = str(defaults.get("last_cleanup_at") or "")
    return defaults


def _save_excel_preview_policy(policy: dict[str, Any]) -> None:
    path = _excel_preview_policy_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(policy, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _preview_excel_root() -> Path:
    return _workspace_dir().resolve()


def _preview_file_item(path: Path) -> dict[str, Any]:
    stat = path.stat()
    root = _preview_excel_root()
    rel = str(path.relative_to(root)).replace("\\", "/")
    try:
        created_at = datetime.fromtimestamp(stat.st_ctime).isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        created_at = ""
    try:
        mtime = datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds")
    except (OSError, OverflowError, ValueError):
        mtime = ""
    return {
        "id": rel,
        "path": rel,
        "filename": path.name,
        "size": stat.st_size,
        "created_at": created_at,
        "mtime": mtime,
        "staging": path.name.lower().endswith(".part.xlsx"),
    }


def _list_preview_excel_files() -> list[dict[str, Any]]:
    root = _preview_excel_root()
    if not root.exists():
        return []
    files: list[Path] = []
    for path in root.rglob("*.xlsx"):
        try:
            if not path.is_file() or path.name.startswith("~$"):
                continue
            path.relative_to(root)
        except (OSError, ValueError):
            continue
        files.append(path)

    def mtime_key(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    files.sort(key=mtime_key, reverse=True)
    items: list[dict[str, Any]] = []
    for path in files[:500]:
        try:
            items.append(_preview_file_item(path))
        except OSError:
            continue
    return items


def _resolve_preview_excel(raw: Any) -> Path:
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        raise ValueError("请选择 Excel 文件")
    if ".." in text or text.startswith("/") or ":" in text:
        raise ValueError("Excel 文件路径无效")
    path_value = Path(text)
    if path_value.is_absolute():
        raise ValueError("Excel 文件路径无效")
    root = _preview_excel_root()
    path = (root / path_value).resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise ValueError("文件必须位于当前用户目录") from exc
    if path.suffix.lower() != ".xlsx":
        raise ValueError("仅支持 .xlsx 文件")
    if not path.is_file():
        raise FileNotFoundError(f"未找到文件：{text}")
    return path


def _excel_cell_json(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (str, int, float, bool)):
        return value
    iso = getattr(value, "isoformat", None)
    if callable(iso):
        try:
            return iso()
        except Exception:  # noqa: BLE001
            pass
    return str(value)


def _split_excel_formula_args(args_text: str) -> list[str]:
    parts: list[str] = []
    start = 0
    depth = 0
    in_quote = False
    quote_char = ""
    for index, char in enumerate(args_text):
        if in_quote:
            if char == quote_char:
                in_quote = False
            continue
        if char in ('"', "'"):
            in_quote = True
            quote_char = char
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif char == "," and depth == 0:
            parts.append(args_text[start:index].strip())
            start = index + 1
    parts.append(args_text[start:].strip())
    return [part for part in parts if part]


def _excel_column_index(value: Any) -> int:
    text = str(value or "").strip().upper()
    result = 0
    for char in text:
        if not "A" <= char <= "Z":
            return 0
        result = (result * 26) + (ord(char) - 64)
    return result


def _parse_excel_address(token: str) -> tuple[int | None, int]:
    """Return ``(row, column)``; ``row`` is ``None`` for a whole-column address."""
    text = str(token or "").strip()
    if "!" in text:
        text = text.rsplit("!", 1)[-1]
    match = re.match(r"^\$?([A-Za-z]{1,3})(?:\$?([1-9]\d*))?$", text)
    if not match:
        raise ValueError(f"无法识别的单元格地址：{token}")
    column = _excel_column_index(match.group(1))
    if not column:
        raise ValueError(f"无法识别的列地址：{token}")
    return (int(match.group(2)) if match.group(2) else None), column


def _parse_excel_reference(token: str) -> tuple[str, int, int | None, int, int | None]:
    """Parse an Excel reference into ``(sheet, min_row, max_row, min_col, max_col)``.

    ``max_row``/``max_col`` can be ``None`` when the reference spans a whole row or
    column; callers resolve those against the worksheet dimensions.
    """
    text = str(token or "").strip()
    sheet = ""
    if "!" in text:
        sheet, text = text.rsplit("!", 1)
        sheet = sheet.strip().strip("'")
    if ":" in text:
        left, right = text.split(":", 1)
        left_row, left_col = _parse_excel_address(left)
        right_row, right_col = _parse_excel_address(right)
        min_col = min(left_col, right_col)
        max_col = max(left_col, right_col)
        if left_row is None and right_row is None:
            return sheet, 1, None, min_col, max_col
        if left_row is None or right_row is None:
            raise ValueError(f"无法识别单元格范围：{token}")
        return sheet, min(left_row, right_row), max(left_row, right_row), min_col, max_col
    row, column = _parse_excel_address(text)
    if row is None:
        return sheet, 1, None, column, column
    return sheet, row, row, column, column


def _resolve_excel_reference_values(
    wb: Any,
    ws: Any,
    token: str,
    cache: dict[tuple[Any, ...], list[Any]],
) -> list[Any]:
    sheet, min_row, max_row, min_col, max_col = _parse_excel_reference(token)
    target = wb[sheet] if sheet else ws
    sheet_rows = max(0, int(target.max_row or 0))
    sheet_cols = max(0, int(target.max_column or 0))
    min_row = max(1, int(min_row))
    max_row = sheet_rows if max_row is None else min(sheet_rows, int(max_row))
    min_col = max(1, int(min_col))
    max_col = sheet_cols if max_col is None else min(sheet_cols, int(max_col))
    if sheet_rows <= 0 or sheet_cols <= 0 or min_row > max_row or min_col > max_col:
        return []
    key = (target.title, min_row, max_row, min_col, max_col)
    if key not in cache:
        raw_rows = target.iter_rows(
            min_row=min_row,
            max_row=max_row,
            min_col=min_col,
            max_col=max_col,
            values_only=True,
        )
        cache[key] = [cell for row in raw_rows for cell in row]
    return list(cache[key])


def _numeric_excel_values(values: list[Any]) -> list[float]:
    numbers: list[float] = []
    for value in values:
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            numbers.append(float(value))
            continue
        if isinstance(value, str):
            text = value.strip()
            if not text:
                continue
            try:
                numbers.append(float(text))
            except ValueError:
                continue
    return numbers


def _format_excel_number(value: float) -> int | float:
    if value.is_integer():
        return int(value)
    return value


def _evaluate_excel_formula(
    wb: Any,
    ws: Any,
    formula: Any,
    cache: dict[tuple[Any, ...], list[Any]],
) -> Any:
    text = str(formula or "").strip()
    if not text.startswith("="):
        return formula
    body = text[1:].strip()
    if not body:
        return formula
    match = re.match(r"^([A-Za-z_][A-Za-z0-9_.]*)\s*\((.*)\)$", body, re.S)
    if not match:
        try:
            values = _resolve_excel_reference_values(wb, ws, body, cache)
        except (TypeError, ValueError):
            return formula
        return values[0] if values else None

    function_name = match.group(1).upper()
    args = _split_excel_formula_args(match.group(2).strip())

    if function_name == "SUBTOTAL":
        if not args:
            return formula
        try:
            code = int(float(args[0]))
        except ValueError:
            return formula
        subtotal_values: list[Any] = []
        for arg in args[1:]:
            if len(arg) >= 2 and arg[0] == arg[-1] and arg[0] in ('"', "'"):
                subtotal_values.append(arg[1:-1])
                continue
            try:
                float(arg)
                subtotal_values.append(float(arg))
                continue
            except ValueError:
                pass
            try:
                subtotal_values.extend(_resolve_excel_reference_values(wb, ws, arg, cache))
            except (TypeError, ValueError):
                continue
        subtotal_numbers = _numeric_excel_values(subtotal_values)
        if code in (1, 101):
            return _format_excel_number(sum(subtotal_numbers) / len(subtotal_numbers)) if subtotal_numbers else None
        if code in (2, 102):
            return len(subtotal_numbers)
        if code in (3, 103):
            return sum(1 for value in subtotal_values if value not in (None, ""))
        if code in (4, 104):
            return _format_excel_number(max(subtotal_numbers)) if subtotal_numbers else None
        if code in (5, 105):
            return _format_excel_number(min(subtotal_numbers)) if subtotal_numbers else None
        if code in (9, 109):
            return _format_excel_number(sum(subtotal_numbers))
        return formula

    values: list[Any] = []
    for arg in args:
        if len(arg) >= 2 and arg[0] == arg[-1] and arg[0] in ('"', "'"):
            values.append(arg[1:-1])
            continue
        try:
            float(arg)
            values.append(float(arg))
            continue
        except ValueError:
            pass
        try:
            values.extend(_resolve_excel_reference_values(wb, ws, arg, cache))
        except (TypeError, ValueError):
            continue

    numbers = _numeric_excel_values(values)
    if function_name == "SUM":
        return _format_excel_number(sum(numbers))
    if function_name == "AVERAGE":
        return _format_excel_number(sum(numbers) / len(numbers)) if numbers else None
    if function_name == "COUNT":
        return len(numbers)
    if function_name == "COUNTA":
        return sum(1 for value in values if value not in (None, ""))
    if function_name == "MIN":
        return _format_excel_number(min(numbers)) if numbers else None
    if function_name == "MAX":
        return _format_excel_number(max(numbers)) if numbers else None
    return formula


def _read_excel_preview_payload(path: Path, sheet: str, limit: int, offset: int) -> dict[str, Any]:
    from openpyxl import load_workbook

    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    wb = load_workbook(path, read_only=True, data_only=False)
    try:
        sheets = list(wb.sheetnames)
        selected = sheet if sheet in sheets else (sheets[0] if sheets else "")
        if not selected:
            return {
                "sheets": [],
                "sheet": "",
                "total_rows": 0,
                "total_columns": 0,
                "limit": limit,
                "offset": 0,
                "has_more": False,
                "truncated_columns": False,
                "headers": [],
                "rows": [],
            }
        ws = wb[selected]
        max_row = max(0, int(ws.max_row or 0))
        max_column = max(0, int(ws.max_column or 0))
        header_row = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), ())
        header = [_excel_cell_json(cell) for cell in (header_row or ())]
        if max_column:
            header = header[:max_column]
        total_rows = max(0, max_row - 1)
        start_row = min(offset + 2, max_row + 1)
        end_row = min(max_row, start_row + limit - 1)
        raw_rows: list[tuple[Any, ...]] = []
        if start_row <= end_row:
            raw_rows = list(ws.iter_rows(min_row=start_row, max_row=end_row, values_only=True))
        preview_columns = min(max_column or len(header), 200)
        formula_cache: dict[tuple[Any, ...], list[Any]] = {}

        def preview_cell(cell: Any) -> Any:
            if isinstance(cell, str) and cell.startswith("="):
                return _excel_cell_json(_evaluate_excel_formula(wb, ws, cell, formula_cache))
            return _excel_cell_json(cell)

        header = [preview_cell(cell) for cell in (header or ())[:preview_columns]]
        rows = [
            [preview_cell(cell) for cell in (row or ())[:preview_columns]]
            for row in raw_rows
        ]
        return {
            "sheets": sheets,
            "sheet": selected,
            "total_rows": total_rows,
            "total_columns": max_column,
            "limit": limit,
            "offset": offset,
            "has_more": offset + len(rows) < total_rows,
            "truncated_columns": max_column > preview_columns,
            "headers": header[:preview_columns],
            "rows": rows,
        }
    finally:
        wb.close()


def _search_excel_preview_payload(
    path: Path,
    query: str,
    *,
    sheet: str = "",
    match_case: bool = False,
    entire_cell: bool = False,
    max_results: int = 500,
) -> dict[str, Any]:
    """Search displayed cell values in a preview workbook.

    Formula cells are evaluated with the same lightweight formula engine used by
    the preview so matches align with what the user sees in the table.
    """
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter

    query = str(query or "")
    if not query:
        raise ValueError("请输入查找内容")
    max_results = max(1, min(int(max_results), 1000))
    wb = load_workbook(path, read_only=True, data_only=False)
    try:
        sheet_names = list(wb.sheetnames)
        target_sheets = sheet_names if not sheet else ([sheet] if sheet in sheet_names else [])
        needle = query if match_case else query.lower()
        matches: list[dict[str, Any]] = []
        truncated = False
        formula_cache: dict[tuple[Any, ...], list[Any]] = {}
        for sheet_name in target_sheets:
            if not sheet_name or sheet_name not in wb.sheetnames:
                continue
            ws = wb[sheet_name]
            max_row = max(0, int(ws.max_row or 0))
            max_col = max(0, int(ws.max_column or 0))
            if not max_row or not max_col:
                continue
            for row_number, row in enumerate(
                ws.iter_rows(min_row=1, max_row=max_row, values_only=True),
                start=1,
            ):
                for column_number, raw_value in enumerate(row[:max_col], start=1):
                    value = raw_value
                    if isinstance(value, str) and value.startswith("="):
                        value = _evaluate_excel_formula(wb, ws, value, formula_cache)
                    if value is None:
                        continue
                    text = str(value)
                    haystack = text if match_case else text.lower()
                    is_match = haystack == needle if entire_cell else needle in haystack
                    if not is_match:
                        continue
                    matches.append(
                        {
                            "sheet": sheet_name,
                            "row": row_number,
                            "data_index": row_number - 2 if row_number > 1 else -1,
                            "column": column_number,
                            "column_letter": get_column_letter(column_number),
                            "value": _excel_cell_json(value),
                        }
                    )
                    if len(matches) >= max_results:
                        truncated = True
                        break
                if truncated:
                    break
            if truncated:
                break
        return {
            "query": query,
            "sheet": sheet,
            "sheets": sheet_names,
            "match_case": match_case,
            "entire_cell": entire_cell,
            "total_matches": len(matches),
            "truncated": truncated,
            "matches": matches,
        }
    finally:
        wb.close()


def _expired_preview_files(retention_days: int) -> list[dict[str, Any]]:
    if retention_days <= 0:
        return []
    threshold = time.time() - (retention_days * 86400)
    expired: list[dict[str, Any]] = []
    for item in _list_preview_excel_files():
        try:
            path = _resolve_preview_excel(item["id"])
            if path.stat().st_mtime < threshold:
                expired.append(item)
        except (OSError, ValueError, FileNotFoundError):
            continue
    return expired


def _cleanup_preview_files(retention_days: int) -> list[str]:
    if retention_days <= 0:
        return []
    deleted: list[str] = []
    for item in _expired_preview_files(retention_days):
        try:
            path = _resolve_preview_excel(item["id"])
            path.unlink()
            deleted.append(item["filename"])
        except (OSError, ValueError, FileNotFoundError):
            continue
    return deleted


def _maybe_auto_cleanup_preview_files() -> list[str]:
    policy = _load_excel_preview_policy()
    if not policy["enabled"] or not policy["auto_cleanup"] or policy["retention_days"] <= 0:
        return []
    today = datetime.now().strftime("%Y-%m-%d")
    if policy["last_cleanup_at"] == today:
        return []
    deleted = _cleanup_preview_files(int(policy["retention_days"]))
    policy["last_cleanup_at"] = today
    _save_excel_preview_policy(policy)
    return deleted


@app.get("/api/env-sites")
def api_env_sites():
    """多环境快捷连接（按 sites.json 已配置站点）。未配置时 configured=false。"""
    payload = _load_env_sites()
    public_payload = {
        **payload,
        "sites": {
            key: _public_connection_config(site)
            for key, site in (payload.get("sites") or {}).items()
        },
    }
    return jsonify({"success": True, **public_payload})


def _platform_site_client(env: str, *, otp_code: str = "", force_refresh: bool = False):
    """用指定环境的服务端凭据创建 ai-cloud 管理端会话。"""
    env_key = str(env or "").strip().lower()
    _ensure_batch()
    sites = _load_env_sites().get("sites") or {}
    site = sites.get(env_key)
    if not isinstance(site, dict) or not site.get("base_url"):
        raise ValueError(f"站点 {env_key} 不存在或未配置")

    # _parse_auth 会按 base_url 从 env/sites.json 补齐 TOTP 原始密钥；凭据不返回浏览器。
    auth = _parse_auth({
        "base_url": site.get("base_url"),
        "username": site.get("username"),
        "password": site.get("password"),
        "access_token": site.get("access_token"),
        "user_id": site.get("user_id"),
    })
    if otp_code:
        auth["otp_code"] = str(otp_code).strip()
    client = BATCH["platform_connected_client"](
        str(site["base_url"]),
        auth,
        force_refresh=force_refresh,
    )
    return env_key, site, client


def _platform_read(env: str, operation, *args, **kwargs):
    """只读请求遇到失效会话时强制重连，并且仅重试一次。"""
    env_key, _site, client = _platform_site_client(env)
    try:
        data = operation(client, *args, **kwargs)
    except requests.HTTPError as exc:
        if exc.response is None or exc.response.status_code != 401:
            raise
        env_key, _site, client = _platform_site_client(env, force_refresh=True)
        data = operation(client, *args, **kwargs)
    return env_key, data


@app.get("/api/platform/sites")
def api_platform_sites():
    """仅返回可选环境与地址，账号、密码和 TOTP 永不下发给浏览器。"""
    _ensure_batch()
    sites = _load_env_sites().get("sites") or {}
    scopes = _env_site_scope_map()
    items = [
        {
            "env": env,
            "label": str(site.get("label") or env.upper()),
            "base_url": str(site.get("base_url") or ""),
            "configured": bool(site.get("base_url")),
            "username": str(site.get("username") or ""),
            "has_password": bool(site.get("password")),
            "has_totp_secret": bool(site.get("has_totp_secret")),
            "scope": scopes.get(env, "shared"),
            "editable": _current_user_is_superadmin() or scopes.get(env, "shared") == "user",
        }
        for env, site in sites.items()
    ]
    return jsonify({"success": True, "data": items})


@app.post("/api/platform/sites")
def api_platform_site_create():
    """新增 NA 信息页自定义站点；不回传敏感字段。"""
    body = request.get_json(silent=True) or {}
    try:
        data = _create_env_site_config(body)
        IDENTITY.store.audit("platform.site.created", resource=f"env:{data['env']}", detail={"env": data["env"], "label": data.get("label", "")})
        return jsonify({"success": True, "data": data, "message": "站点已新增"})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.put("/api/platform/sites/order")
def api_platform_site_order():
    """保存预设站点拖拽顺序；工作台与 NA 信息共用同一份顺序。"""
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    try:
        raw_order = body.get("envs", body.get("order"))
        order = _set_env_site_order(raw_order)
        IDENTITY.store.audit("platform.site.reordered", resource="env:sites", detail={"envs": order})
        return jsonify({"success": True, "data": {"order": order}, "message": "预设顺序已保存"})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.put("/api/platform/sites/<env>")
def api_platform_site_update(env: str):
    """编辑 NA 信息页站点；密码/TOTP 留空则保持原值。"""
    body = request.get_json(silent=True) or {}
    try:
        data = _update_env_site_config(env, body)
        IDENTITY.store.audit("platform.site.updated", resource=f"env:{env}", detail={"env": env, "label": data.get("label", "")})
        return jsonify({"success": True, "data": data, "message": "站点已更新"})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.delete("/api/platform/sites/<env>")
def api_platform_site_delete(env: str):
    try:
        data = _delete_env_site_config(env)
        IDENTITY.store.audit("platform.site.deleted", resource=f"env:{env}", detail={"env": env, "label": data.get("label", "")})
        return jsonify({"success": True, "data": data, "message": "站点已删除"})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/platform/<env>/session")
def api_platform_session(env: str):
    """预热指定 NA 站点会话；只返回非敏感登录状态，凭据不出服务端。"""
    try:
        body = request.get_json(silent=True) or {}
        env_key, site, client = _platform_site_client(env, otp_code=str(body.get("otp_code") or "").strip())
        return jsonify({
            "success": True,
            "env": env_key,
            "data": {
                "base_url": str(site.get("base_url") or ""),
                "user_id": int(client.user_id or 0),
                "role": int(client.role or 0),
                "cached": bool(getattr(client, "session_cache_hit", False)),
                "expires_at": float(getattr(client, "session_cache_expires_at", 0) or 0),
            },
            "message": "会话已就绪",
        })
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.get("/api/platform/<env>/capabilities")
def api_platform_capabilities(env: str):
    """探测并缓存当前 NA 版本可用的编辑器接口，避免自建接口被误认为必选。"""
    try:
        env_key, _site, client = _platform_site_client(env)
        force_refresh = str(request.args.get("refresh") or "").lower() in {"1", "true"}
        capabilities = BATCH["platform_probe_capabilities"](client, force_refresh=force_refresh)
        return jsonify({"success": True, "env": env_key, "data": capabilities})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.get("/api/platform/<env>/channels")
def api_platform_channels(env: str):
    try:
        env_key, data = _platform_read(env, BATCH["platform_list_channels"])
        return jsonify({"success": True, "env": env_key, "data": data})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.get("/api/platform/<env>/groups")
def api_platform_groups(env: str):
    try:
        env_key, data = _platform_read(env, BATCH["platform_list_groups"])
        return jsonify({"success": True, "env": env_key, "data": data})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.get("/api/platform/<env>/channels/<int:channel_id>")
def api_platform_channel_detail(env: str, channel_id: int):
    try:
        env_key, data = _platform_read(env, BATCH["platform_get_channel"], channel_id)
        return jsonify({"success": True, "env": env_key, "data": data})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.put("/api/platform/<env>/channels/<int:channel_id>")
def api_platform_channel_update(env: str, channel_id: int):
    body = request.get_json(silent=True) or {}
    record = body.get("record")
    if not isinstance(record, dict):
        return jsonify({"success": False, "message": "请提交完整的渠道记录"}), 400
    try:
        env_key, _site, client = _platform_site_client(env)
        data = BATCH["platform_update_channel"](client, channel_id, record)
        IDENTITY.store.audit("platform.channel.updated", resource=f"{env_key}:channel:{channel_id}", detail={"env": env_key, "channel_id": channel_id})
        return jsonify({"success": True, "env": env_key, "data": data, "message": "渠道已更新"})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/platform/<env>/channels/<int:channel_id>/test")
def api_platform_channel_test(env: str, channel_id: int):
    body = request.get_json(silent=True) or {}
    model = str(body.get("model") or "").strip()
    try:
        env_key, _site, client = _platform_site_client(env)
        data = BATCH["platform_test_channel"](client, channel_id, model=model)
        IDENTITY.store.audit("platform.channel.tested", resource=f"{env_key}:channel:{channel_id}", detail={"env": env_key, "channel_id": channel_id, "model": model})
        if not isinstance(data, dict) or not data.get("success"):
            message = str((data or {}).get("message") or "").strip() if isinstance(data, dict) else ""
            return jsonify({"success": False, "env": env_key, "data": data, "message": message or "渠道测试失败"}), 400
        return jsonify({"success": True, "env": env_key, "data": data, "message": str(data.get("message") or "渠道测试完成")})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/platform/<env>/channels/batch-test")
def api_platform_channel_batch_test(env: str):
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"success": False, "message": "请提交有效的批量测试参数"}), 400
    raw_ids = body.get("ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        return jsonify({"success": False, "message": "请至少选择一个渠道"}), 400
    if any(isinstance(value, bool) or not isinstance(value, int) or value <= 0 for value in raw_ids):
        return jsonify({"success": False, "message": "所选渠道包含无效 ID"}), 400
    ids = list(dict.fromkeys(raw_ids))

    try:
        env_key, _site, client = _platform_site_client(env)
        items = []
        succeeded = 0
        failed = 0
        for channel_id in ids:
            try:
                result = BATCH["platform_test_channel"](client, channel_id, model="")
                ok = isinstance(result, dict) and result.get("success") is True
                if ok:
                    succeeded += 1
                    items.append({
                        "id": channel_id,
                        "success": True,
                        "time": result.get("time"),
                        "message": result.get("message"),
                    })
                else:
                    failed += 1
                    message = str((result or {}).get("message") or "").strip() if isinstance(result, dict) else ""
                    items.append({"id": channel_id, "success": False, "message": message or "渠道测试失败"})
            except Exception as exc:  # noqa: BLE001
                failed += 1
                items.append({"id": channel_id, "success": False, "message": _user_facing_error(exc)})

        data = {
            "total": len(ids),
            "succeeded": succeeded,
            "failed": failed,
            "items": items,
        }
        IDENTITY.store.audit(
            "platform.channel.batch_tested",
            resource=f"{env_key}:channel:batch",
            outcome="success" if not failed else "partial",
            detail={"env": env_key, "ids": ids, "total": len(ids), "succeeded": succeeded, "failed": failed},
        )
        message = f"批量测试完成：成功 {succeeded} 项"
        if failed:
            message += f"，失败 {failed} 项"
        return jsonify({"success": True, "env": env_key, "data": data, "message": message})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/platform/<env>/channels/batch-backup-url")
def api_platform_channel_batch_backup_url(env: str):
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"success": False, "message": "请提交有效的批量备用地址参数"}), 400
    raw_ids = body.get("ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        return jsonify({"success": False, "message": "请至少选择一个渠道"}), 400
    if any(isinstance(value, bool) or not isinstance(value, int) or value <= 0 for value in raw_ids):
        return jsonify({"success": False, "message": "所选渠道包含无效 ID"}), 400
    backup_url = str(body.get("backup_url") or "").strip()
    if not backup_url:
        return jsonify({"success": False, "message": "请输入备用 API 地址"}), 400
    ids = list(dict.fromkeys(raw_ids))
    try:
        env_key, _site, client = _platform_site_client(env)
        data = BATCH["platform_set_channel_backup_url"](client, ids, backup_url)
        IDENTITY.store.audit(
            "platform.channel.batch_backup_url",
            resource=f"{env_key}:channel:batch",
            detail={"env": env_key, "ids": ids, "backup_url": backup_url},
        )
        changed = int(data.get("changed") or 0)
        message = f"批量填写备用地址完成：变更 {changed} 项"
        return jsonify({"success": True, "env": env_key, "data": data, "message": message})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/platform/<env>/channels/batch-active-endpoint")
def api_platform_channel_batch_active_endpoint(env: str):
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"success": False, "message": "请提交有效的批量切换主备参数"}), 400
    raw_ids = body.get("ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        return jsonify({"success": False, "message": "请至少选择一个渠道"}), 400
    if any(isinstance(value, bool) or not isinstance(value, int) or value <= 0 for value in raw_ids):
        return jsonify({"success": False, "message": "所选渠道包含无效 ID"}), 400
    target = str(body.get("target") or "").strip().lower()
    if target not in {"primary", "backup"}:
        return jsonify({"success": False, "message": "切换目标仅支持 primary（主地址）或 backup（备用地址）"}), 400
    ids = list(dict.fromkeys(raw_ids))
    try:
        env_key, _site, client = _platform_site_client(env)
        data = BATCH["platform_switch_channel_endpoint"](client, ids, target)
        IDENTITY.store.audit(
            "platform.channel.batch_endpoint_switched",
            resource=f"{env_key}:channel:batch",
            detail={"env": env_key, "ids": ids, "target": target},
        )
        changed = int(data.get("changed") or 0)
        already_active = int(data.get("already_active") or 0)
        message = f"批量切换主备完成：变更 {changed} 项，已处于目标 {already_active} 项"
        return jsonify({"success": True, "env": env_key, "data": data, "message": message})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.put("/api/platform/<env>/channels/<int:channel_id>/status")
def api_platform_channel_status(env: str, channel_id: int):
    body = request.get_json(silent=True) or {}
    status = body.get("status")
    if status not in (1, 2):
        return jsonify({"success": False, "message": "状态仅支持 1（启用）或 2（禁用）"}), 400
    try:
        env_key, _site, client = _platform_site_client(env)
        data = BATCH["platform_update_channel_status"](client, channel_id, status)
        IDENTITY.store.audit("platform.channel.status_updated", resource=f"{env_key}:channel:{channel_id}", detail={"env": env_key, "channel_id": channel_id, "status": status})
        return jsonify({"success": True, "env": env_key, "data": data, "message": "渠道状态已更新"})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.delete("/api/platform/<env>/channels/<int:channel_id>")
def api_platform_channel_delete(env: str, channel_id: int):
    try:
        env_key, _site, client = _platform_site_client(env)
        data = BATCH["platform_delete_channel"](client, channel_id)
        IDENTITY.store.audit("platform.channel.deleted", resource=f"{env_key}:channel:{channel_id}", detail={"env": env_key, "channel_id": channel_id})
        return jsonify({"success": True, "env": env_key, "data": data, "message": "渠道已删除"})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.get("/api/platform/<env>/tokens")
def api_platform_tokens(env: str):
    try:
        env_key, data = _platform_read(env, BATCH["platform_list_tokens"])
        return jsonify({"success": True, "env": env_key, "data": data})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.get("/api/platform/<env>/tokens/<int:token_id>")
def api_platform_token_detail(env: str, token_id: int):
    try:
        env_key, data = _platform_read(env, BATCH["platform_get_token"], token_id)
        return jsonify({"success": True, "env": env_key, "data": data})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.put("/api/platform/<env>/tokens/<int:token_id>")
def api_platform_token_update(env: str, token_id: int):
    body = request.get_json(silent=True) or {}
    record = body.get("record")
    if not isinstance(record, dict):
        return jsonify({"success": False, "message": "请提交完整的令牌记录"}), 400
    try:
        env_key, _site, client = _platform_site_client(env)
        data = BATCH["platform_update_token"](client, token_id, record)
        IDENTITY.store.audit("platform.token.updated", resource=f"{env_key}:token:{token_id}", detail={"env": env_key, "token_id": token_id})
        return jsonify({"success": True, "env": env_key, "data": data, "message": "令牌已更新"})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.put("/api/platform/<env>/tokens/<int:token_id>/status")
def api_platform_token_status(env: str, token_id: int):
    body = request.get_json(silent=True) or {}
    status = body.get("status")
    if status not in (1, 2):
        return jsonify({"success": False, "message": "状态仅支持 1（启用）或 2（禁用）"}), 400
    try:
        env_key, _site, client = _platform_site_client(env)
        data = BATCH["platform_update_token_status"](client, token_id, status)
        IDENTITY.store.audit("platform.token.status_updated", resource=f"{env_key}:token:{token_id}", detail={"env": env_key, "token_id": token_id, "status": status})
        return jsonify({"success": True, "env": env_key, "data": data, "message": "令牌状态已更新"})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.delete("/api/platform/<env>/tokens/<int:token_id>")
def api_platform_token_delete(env: str, token_id: int):
    try:
        env_key, _site, client = _platform_site_client(env)
        data = BATCH["platform_delete_token"](client, token_id)
        IDENTITY.store.audit("platform.token.deleted", resource=f"{env_key}:token:{token_id}", detail={"env": env_key, "token_id": token_id})
        return jsonify({"success": True, "env": env_key, "data": data, "message": "令牌已删除"})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


def _platform_user_failure(exc: BaseException):
    status = 502 if isinstance(exc, requests.RequestException) else 400
    return jsonify({"success": False, "message": _user_facing_error(exc)}), status


@app.get("/api/platform/<env>/users")
def api_platform_users(env: str):
    try:
        query = platform_users.normalize_list_query(
            request.args.get("page"),
            request.args.get("page_size"),
            request.args.get("keyword"),
            request.args.get("group"),
        )
        env_key, _site, client = _platform_site_client(env)
        data = platform_users.list_users(client, query)
        return jsonify({"success": True, "env": env_key, "data": data})
    except Exception as exc:  # noqa: BLE001
        return _platform_user_failure(exc)


@app.get("/api/platform/<env>/users/options")
def api_platform_user_options(env: str):
    try:
        env_key, _site, client = _platform_site_client(env)
        data = platform_users.get_user_options(client)
        return jsonify({"success": True, "env": env_key, "data": data})
    except Exception as exc:  # noqa: BLE001
        return _platform_user_failure(exc)


@app.get("/api/platform/<env>/users/<int:user_id>")
def api_platform_user_detail(env: str, user_id: int):
    try:
        env_key, _site, client = _platform_site_client(env)
        data = platform_users.get_user(client, user_id)
        return jsonify({"success": True, "env": env_key, "data": data})
    except Exception as exc:  # noqa: BLE001
        return _platform_user_failure(exc)


@app.post("/api/platform/<env>/users")
def api_platform_user_create(env: str):
    try:
        record = platform_users.validate_create_record(request.get_json(silent=True))
        env_key, _site, client = _platform_site_client(env)
        data = platform_users.create_user(client, record)
        IDENTITY.store.audit(
            "platform.user.created",
            resource=f"{env_key}:user:new",
            detail={"env": env_key, "username": record["username"]},
        )
        return jsonify({"success": True, "env": env_key, "data": data, "message": "用户创建成功"})
    except Exception as exc:  # noqa: BLE001
        return _platform_user_failure(exc)


@app.put("/api/platform/<env>/users/<int:user_id>")
def api_platform_user_update(env: str, user_id: int):
    try:
        record = platform_users.validate_update_record(user_id, request.get_json(silent=True))
        env_key, _site, client = _platform_site_client(env)
        data = platform_users.update_user(client, record)
        IDENTITY.store.audit(
            "platform.user.updated",
            resource=f"{env_key}:user:{user_id}",
            detail={"env": env_key, "user_id": user_id},
        )
        return jsonify({"success": True, "env": env_key, "data": data, "message": "用户信息已更新"})
    except Exception as exc:  # noqa: BLE001
        return _platform_user_failure(exc)


@app.post("/api/platform/<env>/users/<int:user_id>/manage")
def api_platform_user_manage(env: str, user_id: int):
    try:
        body = request.get_json(silent=True) or {}
        parsed_id, action = platform_users.validate_manage_action(user_id, body.get("action"))
        env_key, _site, client = _platform_site_client(env)
        data = platform_users.manage_user(client, parsed_id, action)
        IDENTITY.store.audit(
            f"platform.user.{action}",
            resource=f"{env_key}:user:{parsed_id}",
            detail={"env": env_key, "user_id": parsed_id, "action": action},
        )
        labels = {
            "enable": "启用",
            "disable": "禁用",
            "delete": "注销",
            "promote": "提升",
            "demote": "降级",
            "promote_root": "设为超级管理员",
            "demote_root": "降为管理员",
        }
        return jsonify({"success": True, "env": env_key, "data": data, "message": f"用户{labels[action]}成功"})
    except Exception as exc:  # noqa: BLE001
        return _platform_user_failure(exc)


@app.delete("/api/platform/<env>/users/<int:user_id>/<kind>")
def api_platform_user_security_reset(env: str, user_id: int, kind: str):
    if kind not in {"passkey", "2fa"}:
        return jsonify({"success": False, "message": "不支持的安全重置操作"}), 404
    try:
        env_key, _site, client = _platform_site_client(env)
        data = platform_users.reset_user_security(client, user_id, kind)
        IDENTITY.store.audit(
            f"platform.user.{kind}_reset",
            resource=f"{env_key}:user:{user_id}",
            detail={"env": env_key, "user_id": user_id, "kind": kind},
        )
        message = "Passkey 已重置" if kind == "passkey" else "2FA 已重置，用户下次登录需重新绑定"
        return jsonify({"success": True, "env": env_key, "data": data, "message": message})
    except Exception as exc:  # noqa: BLE001
        return _platform_user_failure(exc)


@app.post("/api/platform/<env>/<kind>/batch")
def api_platform_batch_action(env: str, kind: str):
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"success": False, "message": "请提交有效的批量操作参数"}), 400
    if kind not in {"channels", "tokens"}:
        return jsonify({"success": False, "message": "批量操作仅支持渠道或令牌"}), 400
    action = str(body.get("action") or "").strip().lower()
    if action not in {"enable", "disable", "delete", "unlimited"}:
        return jsonify({"success": False, "message": "批量操作仅支持启用、禁用、删除或取消额度限制"}), 400
    if action == "unlimited" and kind != "tokens":
        return jsonify({"success": False, "message": "取消额度限制仅支持令牌"}), 400
    raw_ids = body.get("ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        return jsonify({"success": False, "message": "请至少选择一条记录"}), 400
    if any(isinstance(value, bool) or not isinstance(value, int) or value <= 0 for value in raw_ids):
        return jsonify({"success": False, "message": "所选记录包含无效 ID"}), 400
    ids = list(dict.fromkeys(raw_ids))

    resource = "channel" if kind == "channels" else "token"
    label = "渠道" if kind == "channels" else "令牌"
    action_label = {"enable": "启用", "disable": "禁用", "delete": "删除", "unlimited": "取消额度限制"}[action]
    try:
        env_key, _site, client = _platform_site_client(env)
        items = []
        if action == "delete":
            delete_method = client.delete_channels_batch if kind == "channels" else client.delete_tokens_batch
            succeeded = int(delete_method(ids) or 0)
            if succeeded < 0 or succeeded > len(ids):
                raise RuntimeError(f"上游返回了无效的删除数量：{succeeded}")
            failed = len(ids) - succeeded
            if not failed:
                items = [{"id": item_id, "success": True} for item_id in ids]
        elif action == "unlimited":
            succeeded = 0
            failed = 0
            for item_id in ids:
                try:
                    BATCH["platform_set_token_unlimited"](client, item_id)
                    succeeded += 1
                    items.append({"id": item_id, "success": True})
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    items.append({"id": item_id, "success": False, "message": _user_facing_error(exc)})
        else:
            status = 1 if action == "enable" else 2
            status_key = f"platform_update_{resource}_status"
            succeeded = 0
            failed = 0
            for item_id in ids:
                try:
                    BATCH[status_key](client, item_id, status)
                    succeeded += 1
                    items.append({"id": item_id, "success": True})
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    items.append({"id": item_id, "success": False, "message": _user_facing_error(exc)})

        data = {
            "action": action,
            "kind": kind,
            "total": len(ids),
            "succeeded": succeeded,
            "failed": failed,
            "items": items,
        }
        audit_action = {
            "delete": f"platform.{resource}.batch_deleted",
            "unlimited": "platform.token.batch_unlimited",
        }.get(action, f"platform.{resource}.batch_status_updated")
        IDENTITY.store.audit(
            audit_action,
            resource=f"{env_key}:{resource}:batch",
            outcome="success" if not failed else "partial",
            detail={"env": env_key, "action": action, "ids": ids, "total": len(ids), "succeeded": succeeded, "failed": failed},
        )
        message = (
            f"批量取消令牌额度限制完成：成功 {succeeded} 项"
            if action == "unlimited"
            else f"批量{action_label}{label}完成：成功 {succeeded} 项"
        )
        if failed:
            message += f"，失败 {failed} 项"
        return jsonify({"success": True, "env": env_key, "data": data, "message": message})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


_PLATFORM_DASHBOARD_ALLOWED_PATHS = {
    "api/status",
    "api/user/self",
    "api/data",
    "api/data/self",
    "api/uptime/status",
}


@app.get("/api/platform/<env>/dashboard/<path:dashboard_path>")
def api_platform_dashboard_proxy(env: str, dashboard_path: str):
    """性能参数看板专用只读代理；仅放行上游 Dashboard 所需接口。"""
    raw_path = dashboard_path.strip()
    path = raw_path.strip("/")
    if path not in _PLATFORM_DASHBOARD_ALLOWED_PATHS or ".." in path.split("/"):
        return jsonify({"success": False, "message": "不支持的看板接口"}), 404
    try:
        _env_key, _site, client = _platform_site_client(env)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400

    target = f"{client.base_url.rstrip('/')}/{path}"
    if raw_path.endswith("/") and not target.endswith("/"):
        target += "/"
    if request.query_string:
        target = f"{target}?{request.query_string.decode('latin-1')}"
    try:
        upstream = client.session.request(
            "GET",
            target,
            headers={**client._headers(), "Accept": "application/json"},
            timeout=max(int(client.timeout or 30), 120),
        )
    except requests.RequestException as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 502
    return Response(
        upstream.content,
        status=upstream.status_code,
        content_type=upstream.headers.get("Content-Type", "application/json"),
    )


_PLATFORM_UPSTREAM_ALLOWED_PREFIXES = (
    "api/channel",
    "api/group",
    "api/models",
    "api/model_quota",
    "api/status",
    "api/prefill_group",
    "api/token",
    "api/user/2fa/status",
    "api/user/passkey",
    "api/user/models",
    "api/user/self",
    "api/verify",
)


@app.route("/api/platform/<env>/upstream/<path:upstream_path>", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def api_platform_upstream_proxy(env: str, upstream_path: str):
    """供上游真实编辑弹窗使用；上游凭据与会话仅保留在服务端。"""
    raw_path = upstream_path.strip()
    path = raw_path.strip("/")
    if ".." in path.split("/") or not path.startswith(_PLATFORM_UPSTREAM_ALLOWED_PREFIXES):
        return jsonify({"success": False, "message": "不支持的上游接口"}), 404
    try:
        env_key, _site, client = _platform_site_client(env)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400

    target = f"{client.base_url.rstrip('/')}/{path}"
    if raw_path.endswith("/") and not target.endswith("/"):
        target += "/"
    if request.query_string:
        target = f"{target}?{request.query_string.decode('latin-1')}"
    headers = {**client._headers(), "Content-Type": request.headers.get("Content-Type", "application/json")}
    token_payload = request.get_json(silent=True) if request.method in {"POST", "PUT", "PATCH"} else None
    try:
        request_kwargs = {
            "data": request.get_data(),
            "headers": headers,
            "timeout": client.timeout,
        }
        if path == "api/token" or path.startswith("api/token/"):
            if isinstance(token_payload, dict):
                token_payload = client.prepare_token_payload_for_gateway(token_payload)
                headers["Content-Type"] = "application/json"
                request_kwargs["data"] = json.dumps(token_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                request_kwargs["headers"] = headers
            upstream = client._perform_token_request(request.method, target, request_kwargs)
        else:
            upstream = client.session.request(request.method, target, **request_kwargs)
    except requests.RequestException as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 502
    if upstream.status_code == 404 and request.method == "GET":
        try:
            if path == "api/group":
                groups = client.list_user_groups()
                return Response(
                    json.dumps({"success": True, "data": groups}, ensure_ascii=False),
                    status=200,
                    content_type="application/json; charset=utf-8",
                )
            if path == "api/token/model_quota_candidates":
                return jsonify({"success": True, "data": {"candidates": []}})
        except Exception:
            pass
    if (path == "api/token" or path.startswith("api/token/")) and upstream.status_code == 200:
        try:
            payload = upstream.json()
            payload = client._decrypt_token_keys(payload)
            return Response(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                status=upstream.status_code,
                content_type="application/json; charset=utf-8",
            )
        except (ValueError, TypeError, RuntimeError):
            pass
    return Response(upstream.content, status=upstream.status_code, content_type=upstream.headers.get("Content-Type", "application/json"))


def _parse_volc_cred_dict(raw: Any) -> dict[str, Any]:
    """从 dict 解析火山 IAM 凭证；无效则返回空字段。"""
    if not isinstance(raw, dict):
        return {"access_key_id": "", "secret_access_key": "", "region": "cn-beijing"}
    ak = str(raw.get("access_key_id") or raw.get("ak") or "").strip()
    sk = str(raw.get("secret_access_key") or raw.get("sk") or "").strip()
    region = str(raw.get("region") or "cn-beijing").strip() or "cn-beijing"
    return {"access_key_id": ak, "secret_access_key": sk, "region": region}


_DEFAULT_AZURE_SUBSCRIPTION = "76c8315b-d084-4f21-8003-cf6365e711bb"


def _parse_subscription_ids(*sources: Any, default: str | None = _DEFAULT_AZURE_SUBSCRIPTION) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()

    def add(value: Any) -> None:
        if value is None or value is False:
            return
        if isinstance(value, dict):
            add(value.get("id") or value.get("subscription_id") or value.get("guid") or "")
            return
        if isinstance(value, (list, tuple, set)):
            for item in value:
                add(item)
            return
        text = str(value).replace(",", "\n").replace(";", "\n")
        for part in text.splitlines():
            item = part.strip()
            if not item or item.startswith("#"):
                continue
            key = item.lower()
            if key in seen:
                continue
            seen.add(key)
            ids.append(item)

    for src in sources:
        add(src)
    if ids:
        return ids
    fallback = (default or "").strip()
    return [fallback] if fallback else []


def _parse_azure_cred_dict(raw: Any) -> dict[str, Any]:
    """从 dict 解析 Azure 服务主体凭证。"""
    empty_ids = [_DEFAULT_AZURE_SUBSCRIPTION]
    empty = {
        "tenant_id": "",
        "client_id": "",
        "client_secret": "",
        "subscription_id": _DEFAULT_AZURE_SUBSCRIPTION,
        "subscription_ids": list(empty_ids),
    }
    if not isinstance(raw, dict):
        return empty
    tenant = str(raw.get("tenant_id") or raw.get("tenant") or "").strip()
    client_id = str(raw.get("client_id") or raw.get("app_id") or "").strip()
    secret = str(raw.get("client_secret") or raw.get("secret") or "").strip()
    subs = _parse_subscription_ids(
        raw.get("subscription_ids"),
        raw.get("subscriptions"),
        raw.get("subscription_id"),
        raw.get("subscription"),
    )
    return {
        "tenant_id": tenant,
        "client_id": client_id,
        "client_secret": secret,
        "subscription_id": subs[0] if subs else _DEFAULT_AZURE_SUBSCRIPTION,
        "subscription_ids": subs,
    }


def _volc_ready(volc: dict[str, Any]) -> bool:
    return bool(volc.get("access_key_id") and volc.get("secret_access_key"))


def _azure_ready(azure: dict[str, Any]) -> bool:
    return bool(azure.get("tenant_id") and azure.get("client_id") and azure.get("client_secret"))


def _extract_upstream_sections(data: dict[str, Any]) -> tuple[Any, Any]:
    volc_raw = data.get("volc") if isinstance(data.get("volc"), dict) else None
    azure_raw = data.get("azure") if isinstance(data.get("azure"), dict) else None
    upstream = data.get("upstream")
    if isinstance(upstream, dict):
        if isinstance(upstream.get("volc"), dict):
            volc_raw = upstream.get("volc")
        elif volc_raw is None and (upstream.get("access_key_id") or upstream.get("ak")):
            volc_raw = upstream
        if isinstance(upstream.get("azure"), dict):
            azure_raw = upstream.get("azure")
    if volc_raw is None and (data.get("access_key_id") or data.get("ak")):
        volc_raw = data
    if azure_raw is None and data.get("tenant_id") and data.get("client_id"):
        azure_raw = data
    return volc_raw, azure_raw


def _load_upstream_config_for(user_id: int | None = None) -> dict[str, Any]:
    """读取上游凭证。

    层级顺序：共享 env/upstream.json → 共享 env/sites.json#upstream →
    用户 env/users/<user_id>/upstream.json。用户文件按厂商覆盖共享配置，
    未配置的厂商仍会继续沿用共享配置。
    """
    volc = _parse_volc_cred_dict(None)
    azure = _parse_azure_cred_dict(None)
    volc_source = ""
    azure_source = ""
    error = ""

    def apply_file(data: Any, src: str, *, overwrite: bool = False) -> None:
        nonlocal volc, azure, volc_source, azure_source
        if not isinstance(data, dict):
            return
        volc_raw, azure_raw = _extract_upstream_sections(data)
        parsed_volc = _parse_volc_cred_dict(volc_raw)
        parsed_azure = _parse_azure_cred_dict(azure_raw)
        if _volc_ready(parsed_volc) and (overwrite or not _volc_ready(volc)):
            volc = parsed_volc
            volc_source = src
        if _azure_ready(parsed_azure) and (overwrite or not _azure_ready(azure)):
            azure = parsed_azure
            azure_source = src

    if ENV_UPSTREAM_FILE.exists():
        try:
            with ENV_UPSTREAM_FILE.open(encoding="utf-8") as f:
                apply_file(json.load(f), str(ENV_UPSTREAM_FILE.relative_to(NEW_DIR)).replace("\\", "/"))
        except (json.JSONDecodeError, OSError):
            error = "env/upstream.json 无法解析"

    if ENV_SITES_FILE.exists():
        try:
            with ENV_SITES_FILE.open(encoding="utf-8") as f:
                sites_data = json.load(f)
        except json.JSONDecodeError as exc:
            return {
                "configured": False,
                "volc": volc,
                "azure": azure,
                "error": (
                    f"env/sites.json 不是合法 JSON（{exc.msg}，第 {exc.lineno} 行）。"
                    "upstream.volc / upstream.azure 必须写在根对象内。"
                ),
            }
        except OSError:
            sites_data = None
        if isinstance(sites_data, dict):
            apply_file(
                sites_data,
                str(ENV_SITES_FILE.relative_to(NEW_DIR)).replace("\\", "/") + "#upstream",
            )

    user_upstream_path = _user_env_upstream_path(user_id)
    if user_upstream_path and user_upstream_path.exists():
        try:
            with user_upstream_path.open(encoding="utf-8") as f:
                user_data = json.load(f)
        except (json.JSONDecodeError, OSError):
            if not error:
                error = f"env/users/{int(user_id)}/upstream.json 无法解析"
        else:
            user_source = str(user_upstream_path.relative_to(NEW_DIR)).replace("\\", "/")
            apply_file(user_data, user_source, overwrite=True)

    source = " + ".join(dict.fromkeys(x for x in (volc_source, azure_source) if x))
    return {
        "configured": _volc_ready(volc) or _azure_ready(azure),
        "source": source,
        "error": error,
        "volc": volc,
        "azure": azure,
    }


def _load_upstream_config() -> dict[str, Any]:
    """按当前登录用户读取共享 + 个人上游配置。"""
    return _load_upstream_config_for(_current_user_id())


def _missing_volc_cred_message(user_id: int | None = None) -> str:
    """凭证缺失时的说明：example 不会被读取。"""
    cfg = _load_upstream_config_for(_current_user_id() if user_id is None else user_id)
    if cfg.get("error"):
        return str(cfg["error"])
    if ENV_SITES_FILE.exists() or ENV_UPSTREAM_FILE.exists():
        return (
            "已找到配置文件，但 Access Key ID / Secret 为空。"
            "请在 env/sites.json 的 upstream.volc 填写真实 IAM 密钥（不要用星号占位），或在本页手填。"
        )
    example = ENV_DIR / "sites.example.json"
    if example.exists():
        return (
            "未找到 env/sites.json（程序不会读取 sites.example.json）。"
            "请复制 env/sites.example.json 为 env/sites.json，填写真实的 upstream.volc 后再采集；也可在本页手填。"
        )
    return "请填写 Access Key ID / Secret Access Key，或在 env/sites.json 配置 upstream.volc"


def _missing_azure_cred_message(user_id: int | None = None) -> str:
    cfg = _load_upstream_config_for(_current_user_id() if user_id is None else user_id)
    if cfg.get("error"):
        return str(cfg["error"])
    if ENV_SITES_FILE.exists() or ENV_UPSTREAM_FILE.exists():
        return (
            "已找到配置文件，但 Azure 服务主体不完整。"
            "请在 env/sites.json 的 upstream.azure 填写 tenant_id / client_id / client_secret，或在本页手填。"
        )
    return (
        "请填写 Azure 服务主体（tenant_id、client_id、client_secret），"
        "或在 env/sites.json 配置 upstream.azure。"
        "subscription_ids 可填多个订阅 GUID。"
    )


def _resolve_azure_credentials(body: dict[str, Any], *, user_id: int | None = None) -> dict[str, Any]:
    file_cfg = _load_upstream_config_for(_current_user_id() if user_id is None else user_id).get("azure") or {}
    tenant = str(body.get("tenant_id") or body.get("tenant") or file_cfg.get("tenant_id") or "").strip()
    client_id = str(body.get("client_id") or body.get("app_id") or file_cfg.get("client_id") or "").strip()
    secret = str(
        body.get("client_secret") or body.get("secret") or file_cfg.get("client_secret") or ""
    ).strip()
    body_subs = _parse_subscription_ids(
        body.get("subscription_ids"),
        body.get("subscriptions"),
        body.get("subscription_id"),
        body.get("subscription"),
        default="",
    )
    file_subs = list(file_cfg.get("subscription_ids") or []) or _parse_subscription_ids(
        file_cfg.get("subscription_id"),
        default="",
    )
    subs = body_subs or file_subs or [_DEFAULT_AZURE_SUBSCRIPTION]
    return {
        "tenant_id": tenant,
        "client_id": client_id,
        "client_secret": secret,
        "subscription_id": subs[0],
        "subscription_ids": subs,
    }


def _resolve_volc_credentials(body: dict[str, Any], *, user_id: int | None = None) -> tuple[str, str, str]:
    """优先请求体（页面手填），其次 env/upstream.json 或 sites.json。"""
    file_cfg = _load_upstream_config_for(_current_user_id() if user_id is None else user_id).get("volc") or {}
    ak = str(body.get("access_key_id") or body.get("ak") or file_cfg.get("access_key_id") or "").strip()
    sk = str(
        body.get("secret_access_key") or body.get("sk") or file_cfg.get("secret_access_key") or ""
    ).strip()
    region = str(body.get("region") or file_cfg.get("region") or "cn-beijing").strip() or "cn-beijing"
    return ak, sk, region


def _run_volc_collect(
    body: dict[str, Any],
    *,
    use_real_token_reference: bool = True,
    project_dir: Path | None = None,
    user_id: int | None = None,
) -> tuple[Any, str]:
    """采集火山云。成功返回 (stats, "")，失败返回 (None, message)。"""
    ak, sk, region = _resolve_volc_credentials(body, user_id=user_id)
    if not ak or not sk:
        return None, _missing_volc_cred_message(user_id)
    project_names = body.get("project_names") or body.get("projects") or []
    if isinstance(project_names, str):
        project_names = [x.strip() for x in project_names.replace(",", "\n").splitlines() if x.strip()]
    elif not isinstance(project_names, list):
        project_names = []
    include_api_keys = body.get("include_api_keys")
    if include_api_keys is None:
        include_api_keys = True
    real_token_by_ep: dict = {}
    real_token_file = ""
    if include_api_keys and use_real_token_reference:
        real_path = BATCH["find_real_token_reference"]((project_dir or _workspace_dir()) / "excel")
        if real_path is not None:
            real_token_by_ep = BATCH["load_real_tokens_by_deploy_id"](real_path)
            real_token_file = real_path.name
    try:
        stats = BATCH["collect_volc_upstream"](
            ak,
            sk,
            region=region,
            project_names=[str(x) for x in project_names],
            include_api_keys=bool(include_api_keys),
            real_token_by_ep=real_token_by_ep or None,
            real_token_file=real_token_file,
            real_token_excel_dir=(project_dir or _workspace_dir()) / "excel",
        )
    except Exception as exc:  # noqa: BLE001
        return None, _user_facing_error(exc)
    return stats, ""


def _run_azure_collect(body: dict[str, Any], *, user_id: int | None = None) -> tuple[Any, str]:
    """采集 Azure OpenAI。成功返回 (stats, "")，失败返回 (None, message)。"""
    cred = _resolve_azure_credentials(body, user_id=user_id)
    if not (cred["tenant_id"] and cred["client_id"] and cred["client_secret"]):
        return None, _missing_azure_cred_message(user_id)
    include_api_keys = body.get("include_api_keys")
    if include_api_keys is None:
        include_api_keys = True
    try:
        stats = BATCH["collect_azure_upstream"](
            cred["tenant_id"],
            cred["client_id"],
            cred["client_secret"],
            subscription_ids=cred.get("subscription_ids") or [cred["subscription_id"]],
            include_api_keys=bool(include_api_keys),
        )
    except Exception as exc:  # noqa: BLE001
        return None, _user_facing_error(exc)
    return stats, ""


def _volc_collect_payload(stats: Any) -> dict[str, Any]:
    return {
        "endpoints": getattr(stats, "endpoints", 0),
        "projects_ok": getattr(stats, "projects_ok", 0),
        "projects_failed": getattr(stats, "projects_failed", 0),
        "project_results": getattr(stats, "project_results", []),
        "errors": getattr(stats, "errors", []),
        "preview": (getattr(stats, "rows", None) or [])[:8],
        "headers": list(BATCH["UPSTREAM_HEADERS"]),
        "sheet": BATCH["SHEET_VOLC"],
        "token_overlay": getattr(stats, "token_overlay", 0),
        "token_overlay_file": getattr(stats, "token_overlay_file", "") or "",
    }


def _azure_collect_payload(stats: Any) -> dict[str, Any]:
    return {
        "deployments": getattr(stats, "deployments", 0),
        "accounts_ok": getattr(stats, "accounts_ok", 0),
        "accounts_failed": getattr(stats, "accounts_failed", 0),
        "subscriptions_ok": getattr(stats, "subscriptions_ok", 0),
        "subscriptions_failed": getattr(stats, "subscriptions_failed", 0),
        "account_results": getattr(stats, "account_results", []),
        "subscription_results": getattr(stats, "subscription_results", []),
        "errors": getattr(stats, "errors", []),
        "preview": (getattr(stats, "rows", None) or [])[:8],
        "headers": list(BATCH["AZURE_HEADERS"]),
        "sheet": BATCH["SHEET_AZURE"],
    }


def _env_site_payloads() -> list[dict[str, Any]]:
    """取出当前用户可见站点，供采集（含账密，TOTP 由 parse_sites 补齐）。"""
    env_pack = _load_env_sites()
    sites = env_pack.get("sites") or {}
    available = env_pack.get("available") or []
    rows: list[dict[str, Any]] = []
    for env in available:
        item = sites.get(env) or {}
        if not str(item.get("base_url") or "").strip():
            continue
        row = dict(item)
        row["env"] = env
        row.setdefault("label", env)
        row.setdefault("cluster", BATCH["cluster_label"](env))
        rows.append(row)
    return rows


def _overview_include_keys(body: dict[str, Any]) -> bool:
    """⑥ 默认含渠道密钥；仅当请求显式传入 false 时关闭。"""
    if "include_keys" in body:
        return bool(body.get("include_keys"))
    if "include_channel_keys" in body:
        return bool(body.get("include_channel_keys"))
    return True


def _overview_selected_envs(body: dict[str, Any]) -> set[str] | None:
    raw_envs = body.get("site_envs")
    raw_sites = body.get("sites")
    if not isinstance(raw_envs, list) and not isinstance(raw_sites, list):
        return None
    selected = {
        str(item).strip().lower()
        for item in (raw_envs if isinstance(raw_envs, list) else [])
        if str(item).strip()
    }
    selected.update(
        str(item.get("env") or "").strip().lower()
        for item in (raw_sites if isinstance(raw_sites, list) else [])
        if isinstance(item, dict) and str(item.get("env") or "").strip()
    )
    return selected


def _allow_latest(body: dict[str, Any] | None = None) -> bool:
    text = str(request.args.get("allow_latest") or "").strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    return bool((body or {}).get("allow_latest"))


def _optional_source_excel(raw: Any) -> Path | None:
    text = str(raw or "").strip()
    if not text:
        return None
    _ensure_batch()
    return BATCH["resolve_excel_path"](_workspace_dir(), text)


def _excel_query_path(*keys: str, fallback: Path | None = None, expected_kind: str | None = None) -> Path | None:
    """取得查询参数指定的 Excel，并限制其必须属于当前下载栏目。

    通用 `excel/` 路径检查只能阻止目录穿越，不能阻止低权限栏目带入高权限
    文件名。因此只要由请求指定文件，就额外核验其真实产物类型；fallback 是
    当前栏目内部选择的最新文件，无需依赖用户输入。
    """
    for key in keys:
        raw = request.args.get(key)
        if raw:
            path = BATCH["resolve_excel_path"](_workspace_dir(), raw)
            if expected_kind:
                actual_kind = BATCH["artifact_kind_for_filename"](_workspace_dir(), path.name)
                if actual_kind != expected_kind:
                    raise ValueError("所选文件不属于当前功能")
            return path
    return fallback


def _merge_overview_sites(body: dict[str, Any]) -> list[dict[str, Any]]:
    """优先用请求里的站点（可带 otp_code）；否则按 site_envs 过滤 env/sites.json。"""
    raw = [item for item in (body.get("sites") or []) if isinstance(item, dict)]
    selected_envs = body.get("site_envs")
    if isinstance(selected_envs, list):
        selected = {
            str(item.get("env") or "").strip().lower()
            for item in raw
            if isinstance(item, dict) and str(item.get("base_url") or "").strip()
        }
        selected.update(str(item).strip().lower() for item in selected_envs if str(item).strip())
        raw = [item for item in raw if str(item.get("env") or "").strip().lower() in selected]
        if any(str(item.get("base_url") or "").strip() for item in raw):
            return raw
        rows = _env_site_payloads()
        return [row for row in rows if str(row.get("env") or "").strip().lower() in selected]
    if any(str(item.get("base_url") or "").strip() for item in raw):
        return raw
    otp_by_env = {
        str(item.get("env") or "").strip().lower(): str(item.get("otp_code") or "").strip()
        for item in raw
        if str(item.get("otp_code") or "").strip()
    }
    rows = _env_site_payloads()
    for row in rows:
        otp = otp_by_env.get(str(row.get("env") or "").lower())
        if otp:
            row["otp_code"] = otp
    return rows


def _fill_overview_channel_keys(
    excel_path: Path,
    sites: list[Any],
    warnings: list[str],
) -> list[dict[str, Any]]:
    """对已生成的总览文件按环境补密钥；单站失败不打断其它环境。"""
    fills: list[dict[str, Any]] = []
    for site in sites:
        env = str(getattr(site, "env", "") or "")
        label = str(getattr(site, "label", "") or env or getattr(site, "base_url", "") or "站点")
        try:
            result, _saved = BATCH["fill_missing_channel_keys"](
                site=site,
                root_dir=_workspace_dir(),
                excel_path=excel_path,
            )
            fills.append(result)
            if result.get("message"):
                warnings.append(str(result.get("message")))
            for warn in result.get("warnings") or []:
                warnings.append(f"[{label}] {warn}")
        except Exception as exc:  # noqa: BLE001
            item = {
                "env": env,
                "keys_fetched": 0,
                "keys_pending": -1,
                "message": str(exc),
                "error": str(exc),
            }
            fills.append(item)
            warnings.append(f"[{label}] 获取密钥：{exc}")
    try:
        BATCH["refresh_overview_index"](excel_path)
    except Exception:  # noqa: BLE001
        pass
    return fills


def _collect_gateway_workbook(body: dict[str, Any]) -> tuple[Path | None, str, Any]:
    """现场采集③ 网关表到临时文件；失败返回 (None, err, stats)。⑥ 默认含密钥。"""
    raw_sites = _merge_overview_sites(body)
    sites = _batch_parse_sites(raw_sites)
    if not sites:
        return None, "未配置 NA 站点。请填写 env/sites.json 的 test/uat/prod，或先在③采集一份网关表。", None
    include_keys = _overview_include_keys(body)
    tmp = _ensure_excel_dir() / f"_overview_gw_{datetime.now().strftime('%Y%m%d%H%M%S')}.xlsx"
    try:
        stats, saved = BATCH["run_data_summary_collect"](
            sites=sites,
            excel_path=BATCH["default_excel_path"](_workspace_dir()),
            include_keys=include_keys,
            output_path=tmp,
        )
    except Exception as exc:  # noqa: BLE001
        if tmp.exists():
            tmp.unlink()
        return None, _user_facing_error(exc), None
    if getattr(stats, "sites_ok", 0) == 0:
        if tmp.exists():
            tmp.unlink()
        detail = "；".join(list(getattr(stats, "errors", None) or [])[:3])
        return None, detail or "网关站点采集失败", stats
    return Path(saved), "", stats


@app.get("/api/upstream/config")
def api_upstream_config():
    """上游凭证摘要（Secret 脱敏）。"""
    cfg = _load_upstream_config()
    volc = dict(cfg.get("volc") or {})
    azure = dict(cfg.get("azure") or {})
    sk = str(volc.get("secret_access_key") or "")
    azure_secret = str(azure.get("client_secret") or "")
    volc_public = {
        "access_key_id": str(volc.get("access_key_id") or ""),
        "secret_access_key": "***" if sk else "",
        "has_secret": bool(sk),
        "region": str(volc.get("region") or "cn-beijing"),
    }
    azure_subs = list(azure.get("subscription_ids") or []) or [
        str(azure.get("subscription_id") or _DEFAULT_AZURE_SUBSCRIPTION)
    ]
    azure_public = {
        "tenant_id": str(azure.get("tenant_id") or ""),
        "client_id": str(azure.get("client_id") or ""),
        "client_secret": "***" if azure_secret else "",
        "has_secret": bool(azure_secret),
        "subscription_id": azure_subs[0],
        "subscription_ids": azure_subs,
        "ready": _azure_ready(azure),
    }
    return jsonify(
        {
            "success": True,
            "configured": bool(cfg.get("configured")),
            "source": cfg.get("source") or "",
            "error": cfg.get("error") or "",
            "volc": volc_public,
            "azure": azure_public,
        }
    )


@app.get("/api/upstream/volc/info")
def api_upstream_volc_info():
    _ensure_batch()
    excel_path = BATCH["latest_upstream_excel_path"](_workspace_dir())
    exists = bool(excel_path and excel_path.exists())
    stats = BATCH["upstream_workbook_stats"](excel_path) if exists else {"rows": 0, "sheet": BATCH["SHEET_VOLC"]}
    return jsonify(
        {
            "success": True,
            "data": {
                "filename": excel_path.name if exists else "",
                "path": _rel_to_root(excel_path) if exists else "",
                "exists": exists,
                "stem": BATCH["UPSTREAM_EXCEL_STEM"],
                "sheet": BATCH["SHEET_VOLC"],
                "headers": list(BATCH["UPSTREAM_HEADERS"]),
                "summary": stats,
                "note": "与③数据汇总的 ai网关令牌及渠道列表_*.xlsx 相互独立，互不合并。",
            },
        }
    )


@app.post("/api/upstream/volc/test")
def api_upstream_volc_test():
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    ak, sk, region = _resolve_volc_credentials(body)
    if not ak or not sk:
        return jsonify(
            {
                "success": False,
                "message": _missing_volc_cred_message(),
            }
        ), 400
    try:
        data = BATCH["test_volc_connection"](ak, sk, region=region)
        return jsonify(
            {
                "success": True,
                "message": f"连接成功：共 {data.get('project_count', 0)} 个项目",
                "data": data,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream/volc/tokens")
def api_upstream_volc_tokens():
    """查询火山方舟 GetInferenceUsage 用量，密钥只保留在服务端。"""
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    ak, sk, _region = _resolve_volc_credentials(body)
    if not ak or not sk:
        return jsonify({"success": False, "message": _missing_volc_cred_message()}), 400
    try:
        data = BATCH["run_ark_token_usage"](
            ak,
            sk,
            str(body.get("session_token") or "").strip(),
            body,
        )
        return jsonify({"success": True, "data": data})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream/volc/tokens/download")
def api_upstream_volc_tokens_download():
    """导出 Tokens 用量 CSV，文件在浏览器内存中组装后下载。"""
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    ak, sk, _region = _resolve_volc_credentials(body)
    if not ak or not sk:
        return jsonify({"success": False, "message": _missing_volc_cred_message()}), 400
    try:
        data = BATCH["run_ark_token_usage"](
            ak,
            sk,
            str(body.get("session_token") or "").strip(),
            body,
        )
        content = BATCH["ark_token_usage_csv"](data["fields"], data["rows"])
        filename = f"ark_token_usage_{data['query']['StartTime']}_{data['query']['EndTime']}.csv"
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400
    response = Response(content, content_type="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
    return response


@app.post("/api/upstream/volc/collect")
def api_upstream_volc_collect():
    """采集火山云推理接入点，写入独立 Excel（不并入 AI 网关汇总表）。"""
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    stats, err = _run_volc_collect(body)
    if err:
        return jsonify({"success": False, "message": err}), 400
    if not stats.rows:
        return jsonify(
            {
                "success": False,
                "message": "未采集到接入点" + ("：" + "；".join(stats.errors[:3]) if stats.errors else ""),
                "data": {
                    "projects_ok": stats.projects_ok,
                    "projects_failed": stats.projects_failed,
                    "endpoints": 0,
                    "project_results": stats.project_results,
                    "errors": stats.errors,
                },
            }
        ), 400

    excel_path = BATCH["build_upstream_path"](_workspace_dir())
    BATCH["save_upstream_workbook"](excel_path, stats.rows)
    rel = _rel_to_root(excel_path)
    ok = stats.projects_failed == 0
    extra = ""
    if stats.token_overlay:
        extra += f"；已按{stats.token_overlay_file or '火山真实数据'}对齐 token {stats.token_overlay} 条"
    if stats.errors:
        extra += f"；附带警告 {len(stats.errors)} 条"
    payload = _volc_collect_payload(stats)
    payload["file"] = rel
    payload["filename"] = excel_path.name
    return jsonify(
        {
            "success": ok,
            "message": f"已写入 {rel}：{stats.endpoints} 条接入点（项目成功 {stats.projects_ok}，失败 {stats.projects_failed}）{extra}",
            "data": payload,
        }
    )


@app.get("/api/upstream/volc/download")
def api_upstream_volc_download():
    _ensure_batch()
    try:
        excel_path = _excel_query_path("file", "id", fallback=BATCH["latest_upstream_excel_path"](_workspace_dir()), expected_kind="upstream")
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    if not excel_path or not excel_path.exists():
        return jsonify({"success": False, "message": "尚未生成上游 Excel，请先采集火山云"}), 404
    return _send_excel_attachment(excel_path)


def _creation_volc_payload() -> dict[str, Any]:
    body = request.get_json(silent=True) or {}
    if not body:
        body = {key: value for key, value in request.args.items() if key in {
            "access_key_id", "secret_access_key", "region", "ak", "sk"
        }}
    return body


def _creation_volc_creds() -> tuple[str, str, str] | tuple[None, None, str]:
    ak, sk, region = _resolve_volc_credentials(_creation_volc_payload())
    if not ak or not sk:
        return None, None, _missing_volc_cred_message()
    return ak, sk, region


def _creation_request_value(body: dict[str, Any], key: str, default: Any = "") -> Any:
    value = body.get(key, request.args.get(key, default))
    return default if value is None else value


@app.route("/api/upstream-create/volc/projects", methods=["GET"])
@app.route("/api/upstream-create/volc/projects/list", methods=["POST"])
def api_upstream_create_projects():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        rows = BATCH["upstream_create_list_projects"](
            ak,
            sk,
            region=region,
            search=str(_creation_request_value(body, "search")).strip(),
        )
        return jsonify({"success": True, "data": {"items": rows, "total": len(rows)}})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream-create/volc/projects/create")
def api_upstream_create_project():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        row = BATCH["upstream_create_project"](
            ak,
            sk,
            project_name=str(body.get("project_name") or "").strip(),
            owner=str(body.get("owner") or "").strip(),
            display_name=str(body.get("display_name") or "").strip(),
            description=str(body.get("description") or "").strip(),
            parent_project_name=str(body.get("parent_project_name") or "default").strip(),
            region=region,
        )
        return jsonify({"success": True, "message": "项目创建成功", "data": row})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream-create/volc/projects/update")
def api_upstream_create_update_project():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        row = BATCH["upstream_update_project"](
            ak,
            sk,
            project_name=str(body.get("project_name") or "").strip(),
            display_name=str(body.get("display_name") or "").strip(),
            description=str(body.get("description") or "").strip(),
            region=region,
        )
        return jsonify({"success": True, "message": "项目已更新", "data": row})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream-create/volc/projects/delete")
def api_upstream_create_delete_project():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        row = BATCH["upstream_delete_project"](
            ak,
            sk,
            project_name=str(body.get("project_name") or "").strip(),
            region=region,
        )
        return jsonify({"success": True, "message": "项目删除成功", "data": row})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.route("/api/upstream-create/volc/models", methods=["GET", "POST"])
def api_upstream_create_models():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        data = BATCH["upstream_list_models"](
            ak,
            sk,
            search=str(_creation_request_value(body, "search")).strip(),
            page_number=max(1, int(_creation_request_value(body, "page_number", 1))),
            page_size=max(1, min(int(_creation_request_value(body, "page_size", 100)), 100)),
            region=region,
        )
        return jsonify({"success": True, "data": data})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.route("/api/upstream-create/volc/model-versions", methods=["GET", "POST"])
def api_upstream_create_model_versions():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        rows = BATCH["upstream_list_model_versions"](
            ak,
            sk,
            model_name=str(_creation_request_value(body, "model_name")).strip(),
            page_number=max(1, int(_creation_request_value(body, "page_number", 1))),
            page_size=max(1, min(int(_creation_request_value(body, "page_size", 100)), 100)),
            region=region,
        )
        return jsonify({"success": True, "data": {"items": rows}})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.route("/api/upstream-create/volc/models/enabled", methods=["GET", "POST"])
def api_upstream_create_enabled_models():
    _ensure_batch()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        data = BATCH["upstream_list_enabled_models"](
            ak,
            sk,
            region=region,
        )
        return jsonify({"success": True, "data": data})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.route("/api/upstream-create/volc/endpoints", methods=["GET", "POST"])
def api_upstream_create_endpoints():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        rows = BATCH["upstream_list_endpoints"](
            ak,
            sk,
            project_name=str(_creation_request_value(body, "project_name")).strip(),
            region=region,
        )
        return jsonify({"success": True, "data": {"items": rows, "total": len(rows)}})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.route("/api/upstream-create/volc/endpoints/deployed-models", methods=["GET", "POST"])
def api_upstream_create_deployed_models():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        data = BATCH["upstream_list_deployed_models"](
            ak,
            sk,
            project_name=str(_creation_request_value(body, "project_name")).strip(),
            region=region,
        )
        return jsonify({"success": True, "data": data})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream-create/volc/api-keys")
def api_upstream_create_api_keys():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        rows = BATCH["upstream_list_api_keys"](
            ak,
            sk,
            project_name=str(body.get("project_name") or "").strip(),
            region=region,
        )
        return jsonify({"success": True, "data": {"items": rows, "total": len(rows)}})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream-create/volc/api-keys/create")
def api_upstream_create_api_key():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        row = BATCH["upstream_create_api_key"](
            ak,
            sk,
            project_name=str(body.get("project_name") or "").strip(),
            name=str(body.get("name") or "").strip(),
            permission=str(body.get("permission") or "all").strip(),
            model_ids=body.get("model_ids") or [],
            endpoint_ids=body.get("endpoint_ids") or [],
            ip_whitelist_enabled=bool(body.get("ip_whitelist_enabled")),
            ip_whitelist=body.get("ip_whitelist") or [],
            region=region,
        )
        return jsonify({"success": True, "message": "API Key 创建成功", "data": row})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream-create/volc/api-keys/raw")
def api_upstream_create_api_key_raw():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        row = BATCH["upstream_get_raw_api_key"](
            ak,
            sk,
            api_key_id=str(body.get("api_key_id") or "").strip(),
            region=region,
        )
        return jsonify({"success": True, "data": row})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream-create/volc/api-keys/status")
def api_upstream_create_api_key_status():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        row = BATCH["upstream_set_api_key_disabled"](
            ak,
            sk,
            api_key_id=str(body.get("api_key_id") or "").strip(),
            disabled=bool(body.get("disabled")),
            region=region,
        )
        return jsonify({"success": True, "message": "API Key 状态已更新", "data": row})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream-create/volc/api-keys/update")
def api_upstream_update_api_key():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        BATCH["upstream_update_api_key"](
            ak,
            sk,
            api_key_id=str(body.get("api_key_id") or "").strip(),
            name=str(body.get("name") or "").strip(),
            permission=str(body.get("permission") or "all").strip(),
            model_ids=body.get("model_ids") or [],
            endpoint_ids=body.get("endpoint_ids") or [],
            ip_whitelist_enabled=bool(body.get("ip_whitelist_enabled")),
            ip_whitelist=body.get("ip_whitelist") or [],
            region=region,
        )
        return jsonify({"success": True, "message": "API Key 权限已更新"})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream-create/volc/api-keys/delete")
def api_upstream_delete_api_key():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        BATCH["upstream_delete_api_key"](
            ak,
            sk,
            api_key_id=str(body.get("api_key_id") or "").strip(),
            region=region,
        )
        return jsonify({"success": True, "message": "API Key 删除成功"})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream-create/volc/endpoints/create")
def api_upstream_create_endpoint():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        def optional_int(key: str) -> int | None:
            value = str(body.get(key) or "").strip()
            return int(value) if value.isdigit() and int(value) > 0 else None

        row = BATCH["upstream_create_endpoint"](
            ak,
            sk,
            name=str(body.get("name") or "").strip(),
            project_name=str(body.get("project_name") or "").strip(),
            model_name=str(body.get("model_name") or "").strip(),
            model_version=str(body.get("model_version") or "").strip(),
            description=str(body.get("description") or "").strip(),
            rpm=optional_int("rpm"),
            tpm=optional_int("tpm"),
            region=region,
        )
        return jsonify({"success": True, "message": "推理接入点创建成功", "data": row})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream-create/volc/endpoints/update")
def api_upstream_update_endpoint():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        row = BATCH["upstream_update_endpoint"](
            ak,
            sk,
            endpoint_id=str(body.get("endpoint_id") or "").strip(),
            name=str(body.get("name") or "").strip(),
            description=str(body.get("description") or "").strip(),
            region=region,
        )
        return jsonify({"success": True, "message": "接入点信息已更新", "data": row})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream-create/volc/endpoints/stop")
def api_upstream_stop_endpoint():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        row = BATCH["upstream_stop_endpoint"](
            ak,
            sk,
            endpoint_id=str(body.get("endpoint_id") or "").strip(),
            region=region,
        )
        return jsonify({"success": True, "message": "接入点停止成功", "data": row})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream-create/volc/endpoints/start")
def api_upstream_start_endpoint():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        row = BATCH["upstream_start_endpoint"](
            ak,
            sk,
            endpoint_id=str(body.get("endpoint_id") or "").strip(),
            region=region,
        )
        return jsonify({"success": True, "message": "接入点启动成功", "data": row})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream-create/volc/endpoints/delete")
def api_upstream_delete_endpoint():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        row = BATCH["upstream_delete_endpoint"](
            ak,
            sk,
            endpoint_id=str(body.get("endpoint_id") or "").strip(),
            region=region,
        )
        return jsonify({"success": True, "message": "接入点删除成功", "data": row})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream-create/volc/endpoints/rolling-update-all")
def api_upstream_rolling_update_all_endpoints():
    _ensure_batch()
    body = _creation_volc_payload()
    ak, sk, region = _creation_volc_creds()
    if not ak or not sk:
        return jsonify({"success": False, "message": region}), 400
    try:
        dry_run = str(body.get("dry_run", True)).strip().lower() not in {"0", "false", "no"}
        result = BATCH["upstream_rolling_update_all_endpoints"](
            ak,
            sk,
            old_model_name=str(body.get("old_model_name") or "").strip(),
            old_model_version=str(body.get("old_model_version") or "").strip(),
            new_model_name=str(body.get("new_model_name") or "").strip(),
            new_model_version=str(body.get("new_model_version") or "").strip(),
            project_names=body.get("project_names") or [],
            dry_run=dry_run,
            region=region,
        )
        message = "扫描完成，请确认后执行" if dry_run else "批量滚动切换已提交"
        return jsonify({"success": True, "message": message, "data": result})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.get("/api/upstream/bill/info")
def api_upstream_bill_info():
    _ensure_batch()
    excel_path = BATCH["latest_bill_excel_path"](_workspace_dir())
    exists = bool(excel_path and excel_path.exists())
    stats = BATCH["bill_workbook_stats"](excel_path) if exists else {"rows": 0, "sheet": BATCH["SHEET_BILL_DAY"]}
    return jsonify(
        {
            "success": True,
            "data": {
                "filename": excel_path.name if exists else "",
                "path": _rel_to_root(excel_path) if exists else "",
                "exists": exists,
                "stem": BATCH["BILL_EXCEL_STEM"],
                "sheet": BATCH["SHEET_BILL_DAY"],
                "default_period": BATCH["default_bill_period"](),
                "summary": stats,
                "note": "使用与上游信息相同的 IAM Access Key 调费用中心。导出两张表：按天、按月。",
            },
        }
    )


@app.post("/api/upstream/bill/collect")
def api_upstream_bill_collect():
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    ak, sk, region = _resolve_volc_credentials(body)
    if not ak or not sk:
        return jsonify({"success": False, "message": _missing_volc_cred_message()}), 400
    try:
        periods = BATCH["bill_periods_from_payload"](body)
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    items: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    last_saved = None
    last_stats = None
    for period in periods:
        try:
            saved, stats = BATCH["run_volc_bill_export"](
                _workspace_dir(),
                ak,
                sk,
                region=region,
                bill_period=period,
            )
        except ValueError as exc:
            failed.append({"bill_period": period, "error": str(exc)})
            continue
        except BATCH["VolcOpenAPIError"] as exc:
            failed.append({"bill_period": period, "error": str(exc)})
            continue
        except Exception as exc:  # noqa: BLE001
            failed.append({"bill_period": period, "error": _user_facing_error(exc)})
            continue
        last_saved, last_stats = saved, stats
        skip_n = int(stats.skipped_empty_or_default or 0)
        items.append(
            {
                "path": _rel_to_root(saved),
                "filename": saved.name,
                "bill_period": stats.bill_period,
                "source_action": stats.source_action,
                "split_used": stats.split_used,
                "day_rows": stats.day_rows,
                "month_rows": stats.month_rows,
                "raw_count": stats.raw_count,
                "skipped_empty_or_default": skip_n,
                "errors": stats.errors,
            }
        )
    if not items or last_saved is None or last_stats is None:
        detail = "；".join(f"{row['bill_period']}：{row['error']}" for row in failed) or "未采集到账单"
        return jsonify({"success": False, "message": detail, "data": {"failed": failed}}), 400
    stats = last_stats
    rel = _rel_to_root(last_saved)
    extra = ""
    if stats.errors:
        extra = "。" + " ".join(stats.errors)
    skip_n = int(stats.skipped_empty_or_default or 0)
    skip_note = f"，已排除空项目/默认项目 {skip_n} 条" if skip_n else ""
    names = "、".join(row["filename"] for row in items)
    fail_note = f"；失败 {len(failed)} 个月" if failed else ""
    return jsonify(
        {
            "success": True,
            "message": (
                f"已写入 {len(items)} 份（每月一份）：{names}。最新 {rel}：账期 {stats.bill_period}，"
                f"按天 {stats.day_rows} 行、按月 {stats.month_rows} 行（{stats.source_action}）{skip_note}{extra}{fail_note}"
            ),
            "data": {
                "path": rel,
                "filename": last_saved.name,
                "bill_period": stats.bill_period,
                "bill_periods": [row["bill_period"] for row in items],
                "files": items,
                "failed": failed,
                "source_action": stats.source_action,
                "split_used": stats.split_used,
                "day_rows": stats.day_rows,
                "month_rows": stats.month_rows,
                "raw_count": stats.raw_count,
                "skipped_empty_or_default": skip_n,
                "preview_day": stats.rows_day[:20],
                "preview_month": stats.rows_month[:20],
                "headers": list(BATCH["excel_cost_headers"](list(BATCH["VOLC_BILL_HEADERS"]))),
                "errors": stats.errors,
            },
        }
    )


@app.get("/api/upstream/bill/download")
def api_upstream_bill_download():
    _ensure_batch()
    try:
        excel_path = _excel_query_path("file", "id", fallback=BATCH["latest_bill_excel_path"](_workspace_dir()), expected_kind="bill")
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    if not excel_path or not excel_path.exists():
        return jsonify({"success": False, "message": "尚未生成上游账单 Excel，请先采集"}), 404
    return _send_excel_attachment(excel_path)


@app.get("/api/upstream/azure/bill/info")
def api_upstream_azure_bill_info():
    _ensure_batch()
    excel_path = BATCH["latest_azure_bill_excel_path"](_workspace_dir())
    exists = bool(excel_path and excel_path.exists())
    stats = BATCH["azure_bill_workbook_stats"](excel_path) if exists else {"rows": 0, "sheet": BATCH["SHEET_BILL_DAY"]}
    return jsonify(
        {
            "success": True,
            "data": {
                "filename": excel_path.name if exists else "",
                "path": _rel_to_root(excel_path) if exists else "",
                "exists": exists,
                "stem": BATCH["AZURE_BILL_EXCEL_STEM"],
                "sheet": BATCH["SHEET_BILL_DAY"],
                "default_period": BATCH["default_bill_period"](),
                "summary": stats,
                "headers": list(BATCH["excel_cost_headers"](list(BATCH["AZURE_BILL_HEADERS"]))),
                "note": "使用与上游信息相同的 Entra 服务主体调 Cost Management。分组依据资源；导出按天、按月。",
            },
        }
    )


@app.post("/api/upstream/azure/bill/collect")
def api_upstream_azure_bill_collect():
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    cred = _resolve_azure_credentials(body)
    if not (cred["tenant_id"] and cred["client_id"] and cred["client_secret"]):
        return jsonify({"success": False, "message": _missing_azure_cred_message()}), 400
    try:
        periods = BATCH["bill_periods_from_payload"](body)
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    items: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    last_saved = None
    last_stats = None
    for period in periods:
        try:
            saved, stats = BATCH["run_azure_bill_export"](
                _workspace_dir(),
                cred["tenant_id"],
                cred["client_id"],
                cred["client_secret"],
                subscription_ids=cred.get("subscription_ids") or [cred["subscription_id"]],
                bill_period=period,
            )
        except ValueError as exc:
            failed.append({"bill_period": period, "error": str(exc)})
            continue
        except BATCH["AzureARMError"] as exc:
            failed.append({"bill_period": period, "error": str(exc)})
            continue
        except Exception as exc:  # noqa: BLE001
            failed.append({"bill_period": period, "error": _user_facing_error(exc)})
            continue
        last_saved, last_stats = saved, stats
        items.append(
            {
                "path": _rel_to_root(saved),
                "filename": saved.name,
                "bill_period": stats.bill_period,
                "source_action": stats.source_action,
                "day_rows": stats.day_rows,
                "month_rows": stats.month_rows,
                "raw_count": stats.raw_count,
                "currencies": stats.currencies,
                "errors": stats.errors,
            }
        )
    if not items or last_saved is None or last_stats is None:
        detail = "；".join(f"{row['bill_period']}：{row['error']}" for row in failed) or "未采集到账单"
        return jsonify({"success": False, "message": detail, "data": {"failed": failed}}), 400
    stats = last_stats
    rel = _rel_to_root(last_saved)
    extra = ""
    if stats.errors:
        extra = "。" + " ".join(stats.errors)
    currency = "、".join(stats.currencies) if stats.currencies else "CNY"
    names = "、".join(row["filename"] for row in items)
    fail_note = f"；失败 {len(failed)} 个月" if failed else ""
    return jsonify(
        {
            "success": True,
            "message": (
                f"已写入 {len(items)} 份（每月一份）：{names}。最新 {rel}：账期 {stats.bill_period}，"
                f"按天 {stats.day_rows} 行、按月 {stats.month_rows} 行（{stats.source_action}，{currency}）{extra}{fail_note}"
            ),
            "data": {
                "path": rel,
                "filename": last_saved.name,
                "bill_period": stats.bill_period,
                "bill_periods": [row["bill_period"] for row in items],
                "files": items,
                "failed": failed,
                "source_action": stats.source_action,
                "day_rows": stats.day_rows,
                "month_rows": stats.month_rows,
                "raw_count": stats.raw_count,
                "currencies": stats.currencies,
                "preview_day": stats.rows_day[:20],
                "preview_month": stats.rows_month[:20],
                "headers": list(BATCH["excel_cost_headers"](list(BATCH["AZURE_BILL_HEADERS"]))),
                "errors": stats.errors,
            },
        }
    )


@app.get("/api/upstream/azure/bill/download")
def api_upstream_azure_bill_download():
    _ensure_batch()
    try:
        excel_path = _excel_query_path("file", "id", fallback=BATCH["latest_azure_bill_excel_path"](_workspace_dir()), expected_kind="bill_azure")
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    if not excel_path or not excel_path.exists():
        return jsonify({"success": False, "message": "尚未生成 Azure 账单 Excel，请先采集"}), 404
    return _send_excel_attachment(excel_path)


def _run_volc_bill_collect(body: dict[str, Any], period: str) -> tuple[Any, str]:
    ak, sk, region = _resolve_volc_credentials(body)
    if not ak or not sk:
        return None, _missing_volc_cred_message()
    try:
        stats = BATCH["collect_volc_bills"](ak, sk, region=region, bill_period=period)
    except BATCH["VolcOpenAPIError"] as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return None, _user_facing_error(exc)
    return stats, ""


def _run_azure_bill_collect(body: dict[str, Any], period: str) -> tuple[Any, str]:
    cred = _resolve_azure_credentials(body)
    if not (cred["tenant_id"] and cred["client_id"] and cred["client_secret"]):
        return None, _missing_azure_cred_message()
    try:
        stats = BATCH["collect_azure_bills"](
            cred["tenant_id"],
            cred["client_id"],
            cred["client_secret"],
            subscription_ids=cred.get("subscription_ids") or [cred["subscription_id"]],
            bill_period=period,
        )
    except BATCH["AzureARMError"] as exc:
        return None, str(exc)
    except Exception as exc:  # noqa: BLE001
        return None, _user_facing_error(exc)
    return stats, ""


@app.get("/api/upstream/bill/combined/info")
def api_upstream_bill_combined_info():
    _ensure_batch()
    excel_path = BATCH["latest_combined_bill_excel_path"](_workspace_dir())
    exists = bool(excel_path and excel_path.exists())
    stats = (
        BATCH["combined_bill_workbook_stats"](excel_path)
        if exists
        else {"rows": 0, "sheet": "", "sheets": {}, "total_rows": 0}
    )
    return jsonify(
        {
            "success": True,
            "data": {
                "filename": excel_path.name if exists else "",
                "path": _rel_to_root(excel_path) if exists else "",
                "exists": exists,
                "stem": BATCH["BILL_COMBINED_STEM"],
                "sheet": stats.get("sheet") or "",
                "sheets": [
                    BATCH["SHEET_BILL_VOLC_DAY"],
                    BATCH["SHEET_BILL_VOLC_MONTH"],
                    BATCH["SHEET_BILL_AZURE_DAY"],
                    BATCH["SHEET_BILL_AZURE_MONTH"],
                ],
                "default_period": BATCH["default_bill_period"](),
                "headers_volc": list(BATCH["excel_cost_headers"](list(BATCH["VOLC_BILL_HEADERS"]))),
                "headers_azure": list(BATCH["excel_cost_headers"](list(BATCH["AZURE_BILL_HEADERS"]))),
                "summary": stats,
                "note": "同一工作簿四张费用表：火山云按天/按月、Azure 按天/按月。费用列标注 ¥，末行 SUM。",
            },
        }
    )


def _collect_combined_bill_one_month(body: dict[str, Any], period: str) -> tuple[dict[str, Any] | None, str | None]:
    """采集单月火山+Azure，写入一份汇总 Excel。成功返回 (data, None)，失败返回 (None, message)。"""
    volc_stats, volc_err = _run_volc_bill_collect(body, period)
    azure_stats, azure_err = _run_azure_bill_collect(body, period)
    if volc_err and azure_err:
        return None, f"两侧凭证均不可用。火山：{volc_err} Azure：{azure_err}"

    volc_day = list(getattr(volc_stats, "rows_day", None) or []) if volc_stats is not None else []
    azure_day = list(getattr(azure_stats, "rows_day", None) or []) if azure_stats is not None else []
    if not volc_day and not azure_day:
        parts = []
        if volc_err:
            parts.append(f"火山：{volc_err}")
        elif volc_stats is not None:
            extra = "；".join((volc_stats.errors or [])[:3])
            parts.append("火山未采集到账单" + (f"（{extra}）" if extra else ""))
        if azure_err:
            parts.append(f"Azure：{azure_err}")
        elif azure_stats is not None:
            extra = "；".join((azure_stats.errors or [])[:3])
            parts.append("Azure 未采集到账单" + (f"（{extra}）" if extra else ""))
        return None, "未写入汇总表：" + "；".join(parts) if parts else "未采集到任何账单数据"

    excel_path = BATCH["build_combined_bill_path"](_workspace_dir(), bill_period=period)
    BATCH["save_combined_bill_workbook"](excel_path, volc_stats, azure_stats)
    rel = _rel_to_root(excel_path)
    warnings: list[str] = []
    if volc_err:
        warnings.append(f"火山未写入数据：{volc_err}")
    if azure_err:
        warnings.append(f"Azure 未写入数据：{azure_err}")
    if volc_stats is not None:
        warnings.extend(list(volc_stats.errors or []))
    if azure_stats is not None:
        warnings.extend(list(azure_stats.errors or []))
    volc_n = len(volc_day)
    azure_n = len(azure_day)
    volc_m = len(list(getattr(volc_stats, "rows_month", None) or [])) if volc_stats is not None else 0
    azure_m = len(list(getattr(azure_stats, "rows_month", None) or [])) if azure_stats is not None else 0
    volc_ok = volc_stats is not None and not volc_err
    azure_ok = azure_stats is not None and not azure_err
    return {
        "file": rel,
        "filename": excel_path.name,
        "bill_period": period,
        "both_ok": bool(volc_ok and azure_ok),
        "sheets": [
            BATCH["SHEET_BILL_VOLC_DAY"],
            BATCH["SHEET_BILL_VOLC_MONTH"],
            BATCH["SHEET_BILL_AZURE_DAY"],
            BATCH["SHEET_BILL_AZURE_MONTH"],
        ],
        "volc_day_rows": volc_n,
        "volc_month_rows": volc_m,
        "azure_day_rows": azure_n,
        "azure_month_rows": azure_m,
        "volc_error": volc_err,
        "azure_error": azure_err,
        "errors": warnings,
        "headers_volc": list(BATCH["excel_cost_headers"](list(BATCH["VOLC_BILL_HEADERS"]))),
        "headers_azure": list(BATCH["excel_cost_headers"](list(BATCH["AZURE_BILL_HEADERS"]))),
        "preview_volc_day": volc_day[:20],
        "preview_volc_month": (list(getattr(volc_stats, "rows_month", None) or [])[:20] if volc_stats else []),
        "preview_azure_day": azure_day[:20],
        "preview_azure_month": (list(getattr(azure_stats, "rows_month", None) or [])[:20] if azure_stats else []),
    }, None


@app.post("/api/upstream/bill/collect-all")
def api_upstream_bill_collect_all():
    """按账期逐月采集火山云 + Azure，每月各写一份「上游账单_汇总」Excel。"""
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    try:
        periods = BATCH["bill_periods_from_payload"](body)
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400

    files: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    last_ok: dict[str, Any] | None = None
    for period in periods:
        data, err = _collect_combined_bill_one_month(body, period)
        if err:
            failed.append({"bill_period": period, "error": err})
            continue
        files.append(
            {
                "file": data["file"],
                "filename": data["filename"],
                "bill_period": period,
                "both_ok": data["both_ok"],
                "volc_day_rows": data["volc_day_rows"],
                "volc_month_rows": data["volc_month_rows"],
                "azure_day_rows": data["azure_day_rows"],
                "azure_month_rows": data["azure_month_rows"],
                "volc_error": data["volc_error"],
                "azure_error": data["azure_error"],
            }
        )
        last_ok = data

    if not files or last_ok is None:
        first = failed[0]["error"] if failed else "未采集到任何账单数据"
        return jsonify(
            {
                "success": False,
                "message": first,
                "data": {"bill_periods": periods, "failed": failed},
            }
        ), 400

    n_fail = len(failed)
    names = "、".join(item["filename"] for item in files)
    msg = f"已写入 {len(files)} 份汇总 Excel（每月一份）：{names}"
    if n_fail:
        msg += f"；失败 {n_fail} 个月"
    last_warnings = list(last_ok.get("errors") or [])
    if last_warnings:
        msg += f"；最近一月附带警告 {len(last_warnings)} 条"
    all_both_ok = all(bool(item.get("both_ok")) for item in files)
    return jsonify(
        {
            "success": n_fail == 0 and all_both_ok,
            "message": msg,
            "data": {
                **last_ok,
                "file": last_ok.get("file"),
                "filename": last_ok.get("filename"),
                "bill_period": last_ok.get("bill_period"),
                "bill_periods": [item["bill_period"] for item in files],
                "files": files,
                "failed": failed,
            },
        }
    )


@app.get("/api/upstream/bill/combined/download")
def api_upstream_bill_combined_download():
    _ensure_batch()
    try:
        excel_path = _excel_query_path("file", "id", fallback=BATCH["latest_combined_bill_excel_path"](_workspace_dir()), expected_kind="bill_combined")
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    if not excel_path or not excel_path.exists():
        return jsonify({"success": False, "message": "尚未生成汇总账单 Excel，请先点「一键采集全部账单」"}), 404
    return _send_excel_attachment(excel_path)


@app.get("/api/upstream/azure/info")
def api_upstream_azure_info():
    _ensure_batch()
    excel_path = BATCH["latest_azure_upstream_excel_path"](_workspace_dir())
    exists = bool(excel_path and excel_path.exists())
    stats = BATCH["upstream_workbook_stats"](excel_path) if exists else {"rows": 0, "sheet": BATCH["SHEET_AZURE"]}
    return jsonify(
        {
            "success": True,
            "data": {
                "filename": excel_path.name if exists else "",
                "path": _rel_to_root(excel_path) if exists else "",
                "exists": exists,
                "stem": BATCH["UPSTREAM_AZURE_STEM"],
                "sheet": BATCH["SHEET_AZURE"],
                "headers": list(BATCH["AZURE_HEADERS"]),
                "summary": stats,
                "subscription_id": _DEFAULT_AZURE_SUBSCRIPTION,
                "subscription_ids": [_DEFAULT_AZURE_SUBSCRIPTION],
                "note": "与③数据汇总、⑤火山云 Excel 相互独立。",
            },
        }
    )


@app.post("/api/upstream/azure/test")
def api_upstream_azure_test():
    _ensure_batch()
    cred = _resolve_azure_credentials(request.get_json(silent=True) or {})
    if not (cred["tenant_id"] and cred["client_id"] and cred["client_secret"]):
        return jsonify({"success": False, "message": _missing_azure_cred_message()}), 400
    try:
        data = BATCH["test_azure_connection"](
            cred["tenant_id"],
            cred["client_id"],
            cred["client_secret"],
            subscription_ids=cred.get("subscription_ids") or [cred["subscription_id"]],
        )
        sub_n = len(data.get("subscription_ids") or []) or 1
        failed = [item for item in (data.get("subscription_results") or []) if not item.get("success")]
        msg = f"连接成功：{sub_n} 个订阅，共 {data.get('account_count', 0)} 个 Azure OpenAI 账号"
        if failed:
            msg += f"（其中 {len(failed)} 个订阅失败）"
        return jsonify(
            {
                "success": True,
                "message": msg,
                "data": data,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/upstream/azure/collect")
def api_upstream_azure_collect():
    """采集 Azure OpenAI 部署，写入独立 Excel。"""
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    stats, err = _run_azure_collect(body)
    if err:
        return jsonify({"success": False, "message": err}), 400
    if not stats.rows:
        return jsonify(
            {
                "success": False,
                "message": "未采集到部署" + ("：" + "；".join(stats.errors[:3]) if stats.errors else ""),
                "data": {
                    "accounts_ok": stats.accounts_ok,
                    "accounts_failed": stats.accounts_failed,
                    "deployments": 0,
                    "subscriptions_ok": stats.subscriptions_ok,
                    "subscriptions_failed": stats.subscriptions_failed,
                    "account_results": stats.account_results,
                    "subscription_results": stats.subscription_results,
                    "errors": stats.errors,
                },
            }
        ), 400
    excel_path = BATCH["build_azure_upstream_path"](_workspace_dir())
    BATCH["save_upstream_workbook"](
        excel_path,
        stats.rows,
        headers=list(BATCH["AZURE_HEADERS"]),
        sheet_name=BATCH["SHEET_AZURE"],
    )
    rel = _rel_to_root(excel_path)
    ok = stats.accounts_failed == 0 and stats.subscriptions_failed == 0
    extra = f"；附带警告 {len(stats.errors)} 条" if stats.errors else ""
    payload = _azure_collect_payload(stats)
    payload["file"] = rel
    payload["filename"] = excel_path.name
    return jsonify(
        {
            "success": ok,
            "message": (
                f"已写入 {rel}：{stats.deployments} 条部署"
                f"（订阅成功 {stats.subscriptions_ok}，失败 {stats.subscriptions_failed}；"
                f"账号成功 {stats.accounts_ok}，失败 {stats.accounts_failed}）{extra}"
            ),
            "data": payload,
        }
    )


@app.get("/api/upstream/azure/download")
def api_upstream_azure_download():
    _ensure_batch()
    try:
        excel_path = _excel_query_path("file", "id", fallback=BATCH["latest_azure_upstream_excel_path"](_workspace_dir()), expected_kind="upstream")
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    if not excel_path or not excel_path.exists():
        return jsonify({"success": False, "message": "尚未生成 Azure 上游 Excel，请先采集"}), 404
    return _send_excel_attachment(excel_path)


@app.get("/api/upstream/info")
def api_upstream_combined_info():
    """最新一份「火山云 + Azure」汇总 Excel 摘要。"""
    _ensure_batch()
    excel_path = BATCH["latest_combined_upstream_excel_path"](_workspace_dir())
    exists = bool(excel_path and excel_path.exists())
    stats = (
        BATCH["upstream_workbook_stats"](excel_path)
        if exists
        else {"rows": 0, "sheet": f"{BATCH['SHEET_VOLC']} + {BATCH['SHEET_AZURE']}", "sheets": {}, "total_rows": 0}
    )
    sheets = dict(stats.get("sheets") or {})
    return jsonify(
        {
            "success": True,
            "data": {
                "filename": excel_path.name if exists else "",
                "path": _rel_to_root(excel_path) if exists else "",
                "exists": exists,
                "stem": BATCH["UPSTREAM_COMBINED_STEM"],
                "sheet": stats.get("sheet") or "",
                "sheets": [BATCH["SHEET_VOLC"], BATCH["SHEET_AZURE"]],
                "volc_rows": int(sheets.get(BATCH["SHEET_VOLC"]) or 0),
                "azure_rows": int(sheets.get(BATCH["SHEET_AZURE"]) or 0),
                "headers_volc": list(BATCH["UPSTREAM_HEADERS"]),
                "headers_azure": list(BATCH["AZURE_HEADERS"]),
                "summary": stats,
                "note": "同一工作簿两张工作表：火山云、Azure OpenAI。与③ 网关汇总相互独立。",
            },
        }
    )


@app.post("/api/upstream/collect")
def api_upstream_collect_all():
    """一次采集火山云 + Azure OpenAI，写入同一工作簿的两张工作表。"""
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    volc_stats, volc_err = _run_volc_collect(body)
    azure_stats, azure_err = _run_azure_collect(body)
    if volc_err and azure_err:
        return jsonify(
            {
                "success": False,
                "message": f"两侧凭证均不可用。火山：{volc_err} Azure：{azure_err}",
                "data": {"volc_error": volc_err, "azure_error": azure_err},
            }
        ), 400

    volc_rows = list(getattr(volc_stats, "rows", None) or []) if volc_stats is not None else []
    azure_rows = list(getattr(azure_stats, "rows", None) or []) if azure_stats is not None else []
    if not volc_rows and not azure_rows:
        parts = []
        if volc_err:
            parts.append(f"火山：{volc_err}")
        elif volc_stats is not None:
            extra = "；".join((volc_stats.errors or [])[:3])
            parts.append("火山未采集到接入点" + (f"（{extra}）" if extra else ""))
        if azure_err:
            parts.append(f"Azure：{azure_err}")
        elif azure_stats is not None:
            extra = "；".join((azure_stats.errors or [])[:3])
            parts.append("Azure 未采集到部署" + (f"（{extra}）" if extra else ""))
        return jsonify(
            {
                "success": False,
                "message": "未写入汇总表：" + "；".join(parts) if parts else "未采集到任何上游数据",
                "data": {
                    "volc_error": volc_err,
                    "azure_error": azure_err,
                    "volc": _volc_collect_payload(volc_stats) if volc_stats is not None else None,
                    "azure": _azure_collect_payload(azure_stats) if azure_stats is not None else None,
                },
            }
        ), 400

    excel_path = BATCH["build_combined_upstream_path"](_workspace_dir())
    BATCH["save_combined_upstream_workbook"](excel_path, volc_rows, azure_rows)
    rel = _rel_to_root(excel_path)
    warnings: list[str] = []
    if volc_err:
        warnings.append(f"火山未写入数据：{volc_err}")
    if azure_err:
        warnings.append(f"Azure 未写入数据：{azure_err}")
    if volc_stats is not None:
        warnings.extend(list(volc_stats.errors or []))
    if azure_stats is not None:
        warnings.extend(list(azure_stats.errors or []))
    volc_ok = volc_stats is not None and not volc_err and getattr(volc_stats, "projects_failed", 0) == 0
    azure_ok = (
        azure_stats is not None
        and not azure_err
        and getattr(azure_stats, "accounts_failed", 0) == 0
        and getattr(azure_stats, "subscriptions_failed", 0) == 0
    )
    ok = volc_ok and azure_ok and not volc_err and not azure_err
    volc_n = len(volc_rows)
    azure_n = len(azure_rows)
    msg = f"已写入 {rel}：火山云 {volc_n} 行，Azure OpenAI {azure_n} 行（工作表「火山云」「Azure OpenAI」）"
    if warnings:
        msg += f"；附带警告 {len(warnings)} 条"
    return jsonify(
        {
            "success": ok,
            "message": msg,
            "data": {
                "file": rel,
                "filename": excel_path.name,
                "sheets": [BATCH["SHEET_VOLC"], BATCH["SHEET_AZURE"]],
                "volc_rows": volc_n,
                "azure_rows": azure_n,
                "volc_error": volc_err,
                "azure_error": azure_err,
                "errors": warnings,
                "volc": _volc_collect_payload(volc_stats) if volc_stats is not None else None,
                "azure": _azure_collect_payload(azure_stats) if azure_stats is not None else None,
            },
        }
    )


@app.get("/api/upstream/download")
def api_upstream_combined_download():
    _ensure_batch()
    try:
        excel_path = _excel_query_path("file", "id", fallback=BATCH["latest_combined_upstream_excel_path"](_workspace_dir()), expected_kind="upstream")
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    if not excel_path or not excel_path.exists():
        return jsonify({"success": False, "message": "尚未生成汇总 Excel，请先点「一键采集全部上游」"}), 404
    return _send_excel_attachment(excel_path)


@app.get("/api/overview/preferences")
def api_overview_preferences_get():
    """返回当前用户一表总览的站点选择，未保存时默认全选当前已配置站点。"""
    _ensure_batch()
    try:
        return jsonify({"success": True, "data": _overview_preferences_payload()})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.put("/api/overview/preferences")
def api_overview_preferences_put():
    """保存当前用户一表总览选中的站点，下次登录或刷新自动恢复。"""
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    configured_envs = [str(item.get("env") or "").strip().lower() for item in _env_site_payloads()]
    configured_envs = [env for env in configured_envs if env]
    raw_selected = body.get("selected_envs")
    if not isinstance(raw_selected, list):
        return jsonify({"success": False, "message": "请提交 selected_envs 数组"}), 400
    selected_envs: list[str] = []
    for raw in raw_selected:
        env = str(raw or "").strip().lower()
        if env and env in configured_envs and env not in selected_envs:
            selected_envs.append(env)
    _save_overview_preferences({"selected_envs": selected_envs})
    return jsonify({
        "success": True,
        "data": _overview_preferences_payload(),
        "message": "一表总览站点选择已保存",
    })


@app.get("/api/overview/info")
def api_overview_info():
    _ensure_batch()
    excel_path = BATCH["latest_overview_excel_path"](_workspace_dir())
    exists = bool(excel_path and excel_path.exists())
    stats = (
        BATCH["overview_workbook_stats"](excel_path)
        if exists
        else {"rows": 0, "sheet": BATCH["SHEET_INDEX"], "sheets": {}, "total_rows": 0, "volc_rows": 0, "azure_rows": 0}
    )
    gw = BATCH["resolve_gateway_source"](_workspace_dir())
    sources = BATCH["describe_overview_sources"](_workspace_dir())
    key_status = BATCH["scan_channel_key_status"](excel_path if exists else None)
    source_key_status = BATCH["scan_channel_key_status"](gw)
    analysis_path = BATCH["latest_analysis_excel_path"](_workspace_dir())
    analysis_exists = bool(analysis_path and analysis_path.exists())
    analysis_stats = BATCH["analysis_workbook_stats"](analysis_path) if analysis_exists else {}
    balance_path = BATCH["latest_balance_excel_for_analysis"](_workspace_dir())
    return jsonify(
        {
            "success": True,
            "data": {
                "filename": excel_path.name if exists else "",
                "path": _rel_to_root(excel_path) if exists else "",
                "exists": exists,
                "stem": BATCH["OVERVIEW_STEM"],
                "sheet": stats.get("sheet") or BATCH["SHEET_INDEX"],
                "summary": stats,
                "latest_gateway": _rel_to_root(gw) if gw else "",
                "sources": sources,
                "env_sites": [s.get("env") for s in _env_site_payloads()],
                "key_status": key_status,
                "source_key_status": source_key_status,
                "include_keys_default": True,
                "analysis_exists": analysis_exists,
                "analysis_file": _rel_to_root(analysis_path) if analysis_exists else "",
                "analysis_filename": analysis_path.name if analysis_exists else "",
                "analysis_stem": BATCH["ANALYSIS_STEM"],
                "analysis_summary": analysis_stats,
                "latest_balance": _rel_to_root(balance_path) if balance_path else "",
                "latest_balance_filename": balance_path.name if balance_path else "",
                "note": "生成总览始终实时拉取 NA 网关、火山云与 Azure，不读取历史表。缺密钥或遇 429 可继续补全；智能分析会读取所选渠道余额表。",
            },
        }
    )


@app.post("/api/overview/collect")
def api_overview_collect():
    """始终实时拉取网关与两侧上游，不复用任何历史 Excel。"""
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    include_keys = _overview_include_keys(body)
    warnings: list[str] = []
    tmp_gateway: Path | None = None
    gw_stats = None
    volc_stats = None
    azure_stats = None
    gw_err = ""
    volc_err = ""
    azure_err = ""
    key_fills: list[dict[str, Any]] = []
    gateway_path, gw_err, gw_stats = _collect_gateway_workbook(body)
    if gateway_path and gateway_path.name.startswith("_overview_gw_"):
        tmp_gateway = gateway_path
    if not gateway_path and gw_err:
        warnings.append(gw_err)

    volc_stats, volc_err = _run_volc_collect(body, use_real_token_reference=False)
    volc_rows = list(getattr(volc_stats, "rows", None) or []) if volc_stats is not None else []
    if volc_err:
        warnings.append(f"火山现场采集：{volc_err}")

    azure_stats, azure_err = _run_azure_collect(body)
    azure_rows = list(getattr(azure_stats, "rows", None) or []) if azure_stats is not None else []
    if azure_err:
        warnings.append(f"Azure 现场采集：{azure_err}")

    if not gateway_path and not volc_rows and not azure_rows:
        return jsonify(
            {
                "success": False,
                "message": "实时采集未获得数据。请检查所选 NA 环境、站点登录状态及火山云/Azure 上游凭证。",
                "data": {"errors": warnings},
            }
        ), 400

    excel_path = BATCH["build_overview_path"](_workspace_dir())
    try:
        BATCH["save_overview_workbook"](
            excel_path,
            gateway_path=gateway_path,
            volc_rows=volc_rows,
            azure_rows=azure_rows,
            selected_envs=_overview_selected_envs(body),
        )
    finally:
        if tmp_gateway and tmp_gateway.exists():
            try:
                tmp_gateway.unlink()
            except OSError:
                pass

    if include_keys and excel_path.exists():
        sites = _batch_parse_sites(_merge_overview_sites(body))
        pending = int((BATCH["scan_channel_key_status"](excel_path) or {}).get("pending_total") or 0)
        if sites and pending:
            warnings.append("正在按 test/uat/prod 补拉渠道密钥（遇 429 会停下，可稍后继续）")
            key_fills = _fill_overview_channel_keys(excel_path, sites, warnings)
        elif pending and not sites:
            warnings.append("渠道密钥仍缺，但 env/sites.json 无站点，无法连网补拉。请配置后点「继续补全缺失项」。")

    stats = BATCH["overview_workbook_stats"](excel_path)
    key_status = BATCH["scan_channel_key_status"](excel_path)
    rel = _rel_to_root(excel_path)
    gw_ok = gw_stats is not None and getattr(gw_stats, "sites_ok", 0) > 0
    volc_ok = bool(getattr(volc_stats, "rows", None))
    azure_ok = bool(getattr(azure_stats, "rows", None))
    msg = (
        f"已写入 {rel}：网关 {len(stats.get('gateway_sheets') or [])} 张表"
        f"，火山云 {stats.get('volc_rows') or 0} 行，Azure OpenAI {stats.get('azure_rows') or 0} 行"
    )
    if include_keys:
        msg += f"；密钥 {key_status.get('filled_total') or 0}/{key_status.get('channels_total') or 0}"
        if key_status.get("pending_total"):
            msg += f"，仍缺 {key_status.get('pending_total')}（可点「继续补全缺失项」）"
    if warnings:
        msg += f"；附带说明 {len(warnings)} 条"
    return jsonify(
        {
            "success": True,
            "message": msg,
            "data": {
                "file": rel,
                "filename": excel_path.name,
                "sheet": BATCH["SHEET_INDEX"],
                "summary": stats,
                "warnings": warnings,
                "errors": warnings,
                "gateway_live": gw_ok,
                "volc_live": volc_ok,
                "azure_live": azure_ok,
                "include_keys": include_keys,
                "key_status": key_status,
                "key_fills": key_fills,
                "volc": _volc_collect_payload(volc_stats) if volc_stats is not None else None,
                "azure": _azure_collect_payload(azure_stats) if azure_stats is not None else None,
                "site_results": list(getattr(gw_stats, "site_results", None) or []),
            },
        }
    )


@app.post("/api/overview/fill-keys")
def api_overview_fill_keys():
    """按所选总览或盘点 Excel 补全某一环境缺失项（应对 429）。"""
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    sites = _batch_parse_sites(_merge_overview_sites(body))
    if len(sites) != 1:
        return jsonify({"success": False, "message": "继续补全缺失项请每次只选 1 个站点（test / uat / prod）"}), 400
    site = sites[0]
    if not BATCH["has_otp_source"](getattr(site, "otp_code", ""), totp_secret=getattr(site, "totp_secret", "")):
        return jsonify({"success": False, "message": "请填写该站点的二次验证码，或在 env/sites.json 预置 totp_secret"}), 400
    requested_kind = str(body.get("source_kind") or "").strip().lower()
    if requested_kind and requested_kind not in {"summary", "overview"}:
        return jsonify({"success": False, "message": "继续补全来源仅支持盘点表或总览表"}), 400
    excel_path = _optional_source_excel(body.get("source") or body.get("file"))
    if excel_path:
        actual_kind = BATCH["artifact_kind_for_filename"](_workspace_dir(), excel_path.name)
        if actual_kind not in {"summary", "overview"}:
            return jsonify({"success": False, "message": "继续补全来源仅支持盘点表或总览表"}), 400
        if requested_kind and requested_kind != actual_kind:
            return jsonify({"success": False, "message": "继续补全来源类型与所选文件不一致"}), 400
    elif requested_kind == "summary":
        excel_path = BATCH["latest_excel_path"](_workspace_dir())
    else:
        excel_path = BATCH["latest_overview_excel_path"](_workspace_dir())
    if not excel_path or not excel_path.exists():
        return jsonify({"success": False, "message": "请选择总览表或盘点表后再继续补全"}), 404
    try:
        result, saved_path = BATCH["fill_missing_channel_keys"](
            site=site,
            root_dir=_workspace_dir(),
            excel_path=excel_path,
        )
        saved_kind = BATCH["artifact_kind_for_filename"](_workspace_dir(), saved_path.name)
        if saved_kind == "overview":
            BATCH["refresh_overview_index"](saved_path)
        key_status = BATCH["scan_channel_key_status"](saved_path)
        return jsonify(
            {
                "success": True,
                "message": result.get("message") or "补全完成",
                "data": {
                    **result,
                    "file": _rel_to_root(saved_path),
                    "filename": saved_path.name,
                    "key_status": key_status,
                },
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": str(exc)}), 400


@app.get("/api/overview/fill-source-status")
def api_overview_fill_source_status():
    """读取所选总览或盘点 Excel 的密钥/近一月活跃缺失状态。"""
    _ensure_batch()
    kind = str(request.args.get("source_kind") or "").strip().lower()
    if kind not in {"summary", "overview"}:
        return jsonify({"success": False, "message": "继续补全来源仅支持盘点表或总览表"}), 400
    try:
        if kind == "summary":
            excel_path = _excel_query_path(
                "source",
                "file",
                fallback=BATCH["latest_excel_path"](_workspace_dir()),
                expected_kind="summary",
            )
        else:
            excel_path = _excel_query_path(
                "source",
                "file",
                fallback=BATCH["latest_overview_excel_path"](_workspace_dir()),
                expected_kind="overview",
            )
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    if not excel_path or not excel_path.exists():
        return jsonify({"success": False, "message": "请选择总览表或盘点表"}), 404
    return jsonify(
        {
            "success": True,
            "data": {
                "source_kind": kind,
                "file": _rel_to_root(excel_path),
                "filename": excel_path.name,
                "key_status": BATCH["scan_channel_key_status"](excel_path),
            },
        }
    )


@app.get("/api/overview/download")
def api_overview_download():
    _ensure_batch()
    try:
        excel_path = _excel_query_path("file", "id", fallback=BATCH["latest_overview_excel_path"](_workspace_dir()), expected_kind="overview")
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    if not excel_path or not excel_path.exists():
        return jsonify({"success": False, "message": "尚未生成一表总览，请先点「一键生成总览表」"}), 404
    return _send_excel_attachment(excel_path)


@app.get("/api/overview/batch-export")
def api_overview_batch_export():
    """把总览工作表还原为可直接粘贴到批量配置的 TXT。"""
    kind = str(request.args.get("kind") or "").strip().lower()
    if kind not in {"channels", "tokens"}:
        return jsonify({"success": False, "message": "kind 仅支持 channels 或 tokens"}), 400
    include_disabled = str(request.args.get("include_disabled") or "").strip().lower() in {"1", "true", "yes", "on"}
    try:
        excel_path = _excel_query_path(
            "file",
            "id",
            fallback=BATCH["latest_overview_excel_path"](_workspace_dir()),
            expected_kind="overview",
        )
        if not excel_path or not excel_path.exists():
            return jsonify({"success": False, "message": "尚未生成一表总览，请先选择或生成总览表"}), 404
        lines, _stats = BATCH["build_overview_batch_export"](
            excel_path,
            kind,
            include_disabled=include_disabled,
        )
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    if not lines:
        return jsonify({"success": False, "message": "没有可导出的批量配置行；请检查启用状态、密钥、模型或分组字段"}), 404
    filename = BATCH["build_batch_export_filename"](kind)
    return _send_txt_attachment("\n".join(lines) + "\n", filename)


@app.post("/api/overview/analyze")
def api_overview_analyze():
    """对照所选（或 allow_latest）总览的上下游密钥/部署，写入智能分析表。"""
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    source_raw = body.get("source_overview") or body.get("source")
    try:
        if source_raw:
            source = BATCH["resolve_excel_path"](_workspace_dir(), source_raw)
        elif _allow_latest(body):
            source = BATCH["latest_overview_excel_path"](_workspace_dir())
        else:
            return jsonify({"success": False, "message": "请选择总览文件，或传 allow_latest=1"}), 400
        balance = _optional_source_excel(body.get("source_balance"))
        policy = BATCH["load_policy"](NEW_DIR)
        saved, payload = BATCH["run_overview_analysis"](
            _workspace_dir(),
            source=source,
            policy=policy,
            balance_path=balance,
        )
    except FileNotFoundError as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400
    stats = payload.get("stats") or {}
    rel = _rel_to_root(saved)
    if stats.get("balance_file"):
        bal_note = (
            f"，渠道余额 {stats.get('balance_file')}"
            f"：不用 {stats.get('balance_unused') or 0} 条"
            f"、不常用 {stats.get('balance_uncommon') or 0} 条"
        )
    else:
        bal_note = "（未找到渠道余额表，用量未识别；请先在③导出余额）"
    msg = (
        f"已写入 {rel}：高优先级 {stats.get('high') or 0} 条"
        f"，建议处置 {stats.get('actions') or 0} 条"
        f"，已禁用建议 {stats.get('disabled_actions') or 0} 条"
        f"，下游无上游 {stats.get('down_no_up') or 0} 条"
        f"，上游无下游 {stats.get('up_no_down') or 0} 条"
        f"{bal_note}"
    )
    return jsonify(
        {
            "success": True,
            "message": msg,
            "data": {
                "file": rel,
                "filename": saved.name,
                "source": source.name if source else "",
                "stats": stats,
                "policy": policy,
                "sheets": {
                    "建议处置": stats.get("actions") or 0,
                    "已禁用建议": stats.get("disabled_actions") or 0,
                    "批量禁用": stats.get("disable_rows") or 0,
                    "下游无上游": stats.get("down_no_up") or 0,
                    "上游无下游": stats.get("up_no_down") or 0,
                    "环境覆盖": stats.get("coverage") or 0,
                    "密钥共用": stats.get("shared") or 0,
                    "令牌对照": stats.get("tokens") or 0,
                    "匹配明细": stats.get("channels") or 0,
                    "渠道余额": stats.get("balance_rows") or 0,
                },
            },
        }
    )


@app.get("/api/overview/analyze/download")
def api_overview_analyze_download():
    _ensure_batch()
    try:
        excel_path = _excel_query_path("file", "id", fallback=BATCH["latest_analysis_excel_path"](_workspace_dir()), expected_kind="analysis")
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    if not excel_path or not excel_path.exists():
        return jsonify({"success": False, "message": "尚未生成智能分析表，请先点「智能分析」"}), 404
    return _send_excel_attachment(excel_path)


@app.get("/api/artifacts")
def api_artifacts():
    _ensure_batch()
    kind = str(request.args.get("kind") or "").strip()
    try:
        limit = int(request.args.get("limit") or 20)
        items = BATCH["list_artifacts"](_workspace_dir(), kind, limit=limit)
    except (TypeError, ValueError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    return jsonify({"success": True, "data": {"kind": kind, "items": items}})


@app.get("/api/artifacts/download")
def api_artifacts_download():
    _ensure_batch()
    try:
        excel_path = _excel_query_path("file", "id")
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    if not excel_path or not excel_path.exists():
        return jsonify({"success": False, "message": "请指定要下载的产物文件"}), 400
    requested_kind = str(request.args.get("kind") or "").strip().lower()
    actual_kind = BATCH["artifact_kind_for_filename"](_workspace_dir(), excel_path.name)
    required_feature = artifact_feature(actual_kind)
    user = IDENTITY.current_user()
    is_superadmin = bool(user and user.role == ROLE_SUPERADMIN)
    if not requested_kind and not is_superadmin:
        return jsonify({"success": False, "message": "请指定产物类型", "code": "FORBIDDEN"}), 403
    if not actual_kind or not required_feature or not IDENTITY.has_feature(required_feature):
        return jsonify({"success": False, "message": "当前角色无权下载该产物", "code": "FORBIDDEN"}), 403
    if requested_kind and actual_kind != requested_kind:
        return jsonify({"success": False, "message": "产物类型与文件不匹配", "code": "FORBIDDEN"}), 403
    return _send_excel_attachment(excel_path)


@app.get("/api/excel-preview/files")
def api_excel_preview_files():
    """列出当前用户目录下的全部 Excel，供表格预览页切换查看。"""
    try:
        cleaned = _maybe_auto_cleanup_preview_files()
        items = _list_preview_excel_files()
        return jsonify({
            "success": True,
            "data": {
                "items": items,
                "count": len(items),
                "auto_cleaned": cleaned,
            },
        })
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.get("/api/excel-preview/search")
def api_excel_preview_search():
    """在当前 Sheet 或整个工作簿中查找内容，返回可定位到具体行的匹配项。"""
    raw_file = request.args.get("file") or request.args.get("id")
    try:
        path = _resolve_preview_excel(raw_file)
        query = str(request.args.get("q") or request.args.get("query") or "").strip()
        if not query:
            return jsonify({"success": False, "message": "请输入查找内容"}), 400
        sheet = str(request.args.get("sheet") or "").strip()
        match_case = request.args.get("match_case") in ("1", "true", "True", "yes")
        entire_cell = request.args.get("entire_cell") in ("1", "true", "True", "yes")
        max_results = int(request.args.get("limit") or 500)
        payload = _search_excel_preview_payload(
            path,
            query,
            sheet=sheet,
            match_case=match_case,
            entire_cell=entire_cell,
            max_results=max_results,
        )
    except (ValueError, TypeError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": f"无法搜索该 Excel：{_user_facing_error(exc)}"}), 400
    payload.update({"filename": path.name, "id": str(path.relative_to(_preview_excel_root())).replace("\\", "/")})
    return jsonify({"success": True, "data": payload})


@app.get("/api/excel-preview/content")
def api_excel_preview_content():
    """只读预览指定工作簿的某个 sheet，分页返回前若干行。"""
    raw_file = request.args.get("file") or request.args.get("id")
    try:
        path = _resolve_preview_excel(raw_file)
        limit = int(request.args.get("limit") or 100)
        offset = int(request.args.get("offset") or 0)
        sheet = str(request.args.get("sheet") or "").strip()
        payload = _read_excel_preview_payload(path, sheet, limit, offset)
    except (ValueError, TypeError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": f"无法预览该 Excel：{_user_facing_error(exc)}"}), 400
    payload.update({"filename": path.name, "id": str(path.relative_to(_preview_excel_root())).replace("\\", "/")})
    return jsonify({"success": True, "data": payload})


@app.get("/api/excel-preview/download")
def api_excel_preview_download():
    try:
        path = _resolve_preview_excel(request.args.get("file") or request.args.get("id"))
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    return _send_excel_attachment(path)


@app.delete("/api/excel-preview/file")
def api_excel_preview_delete():
    try:
        path = _resolve_preview_excel(request.args.get("file") or request.args.get("id"))
        filename = path.name
        path.unlink()
        return jsonify({
            "success": True,
            "message": f"已销毁 {filename}",
            "data": {"filename": filename, "deleted": True},
        })
    except FileNotFoundError as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    except (ValueError, OSError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400


@app.get("/api/excel-preview/policy")
def api_excel_preview_policy_get():
    policy = _load_excel_preview_policy()
    try:
        expired = _expired_preview_files(int(policy["retention_days"]))
    except (TypeError, ValueError):
        expired = []
    return jsonify({
        "success": True,
        "data": {
            **policy,
            "expired_count": len(expired),
            "expired": expired,
        },
    })


@app.put("/api/excel-preview/policy")
def api_excel_preview_policy_put():
    body = request.get_json(silent=True) or {}
    policy = _load_excel_preview_policy()
    if "enabled" in body:
        policy["enabled"] = bool(body.get("enabled"))
    if "auto_cleanup" in body:
        policy["auto_cleanup"] = bool(body.get("auto_cleanup"))
    if "retention_days" in body:
        try:
            policy["retention_days"] = max(0, int(body.get("retention_days") or 0))
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "清理天数须为非负整数"}), 400
    _save_excel_preview_policy(policy)
    return jsonify({
        "success": True,
        "message": "表格清理策略已保存",
        "data": {
            **policy,
            "expired_count": len(_expired_preview_files(int(policy["retention_days"]))),
        },
    })


@app.post("/api/excel-preview/cleanup")
def api_excel_preview_cleanup():
    body = request.get_json(silent=True) or {}
    policy = _load_excel_preview_policy()
    try:
        retention_days = max(0, int(body.get("retention_days") or policy["retention_days"]))
    except (TypeError, ValueError):
        return jsonify({"success": False, "message": "清理天数须为非负整数"}), 400
    dry_run = bool(body.get("dry_run"))
    expired = _expired_preview_files(retention_days)
    if dry_run:
        return jsonify({
            "success": True,
            "message": f"已匹配 {len(expired)} 个过期 Excel（未删除）",
            "data": {"dry_run": True, "expired_count": len(expired), "expired": expired, "deleted": []},
        })
    deleted = _cleanup_preview_files(retention_days)
    policy["last_cleanup_at"] = datetime.now().strftime("%Y-%m-%d")
    _save_excel_preview_policy(policy)
    return jsonify({
        "success": True,
        "message": f"清理完成：已销毁 {len(deleted)} 个过期 Excel",
        "data": {"dry_run": False, "deleted_count": len(deleted), "deleted": deleted},
    })


@app.get("/api/policy/hygiene")
def api_policy_hygiene_get():
    _ensure_batch()
    policy = BATCH["load_policy"](NEW_DIR)
    return jsonify(
        {
            "success": True,
            "data": {
                **policy,
                "summary": BATCH["policy_summary_text"](policy),
            },
        }
    )


@app.put("/api/policy/hygiene")
def api_policy_hygiene_put():
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    try:
        policy = BATCH["save_policy"](NEW_DIR, body)
    except (TypeError, ValueError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    return jsonify(
        {
            "success": True,
            "message": "卫生策略已保存，下次分析生效",
            "data": {**policy, "summary": BATCH["policy_summary_text"](policy)},
        }
    )


def _iso_from_job_ts(value: Any) -> str:
    if isinstance(value, (int, float)) and value > 0:
        try:
            return datetime.fromtimestamp(value).isoformat(timespec="seconds")
        except (OSError, OverflowError, ValueError):
            return ""
    return str(value or "").strip()


def _workspace_job_item(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(job.get("id") or ""),
        "status": str(job.get("status") or ""),
        "goal": str(job.get("goal") or "").strip()[:80],
        "message": str(job.get("message") or "").strip()[:160],
        "updated_at": _iso_from_job_ts(job.get("updated_at") or job.get("created_at")),
    }


def _artifact_by_kinds(artifacts: list[dict[str, Any]], kinds: tuple[str, ...]) -> dict[str, Any] | None:
    by_kind = {str(item.get("kind") or ""): item for item in artifacts if isinstance(item, dict)}
    for kind in kinds:
        item = by_kind.get(kind)
        if item:
            return item
    return None


@app.get("/api/workspace/summary")
def api_workspace_summary():
    _ensure_batch()
    can_summary = IDENTITY.has_feature(FEATURE_DATA_SUMMARY)
    can_upstream = IDENTITY.has_feature(FEATURE_UPSTREAM)
    can_bill = IDENTITY.has_feature(FEATURE_UPSTREAM_BILL)
    can_overview = IDENTITY.has_feature(FEATURE_OVERVIEW)
    can_agent = IDENTITY.has_feature(FEATURE_AGENT)

    # 只读取当前角色有权查看的产物。不能先把全部产物（尤其是含密钥表）
    # 读进来再过滤响应，否则即使不返回，也会扩大不必要的处理面。
    artifact_items: dict[str, list[dict[str, Any]]] = {}
    artifacts: list[dict[str, Any]] = []
    for kind in ("summary", "upstream", "overview", "analysis", "balance", "bill", "bill_azure", "bill_combined"):
        required_feature = artifact_feature(kind)
        if not required_feature or not IDENTITY.has_feature(required_feature):
            continue
        items = BATCH["list_artifacts"](_workspace_dir(), kind, limit=1)
        artifact_items[kind] = items
        artifacts.extend(items)

    summary_items = artifact_items.get("summary", []) if can_summary else []
    upstream_items = artifact_items.get("upstream", []) if can_upstream else []
    analysis_items = artifact_items.get("analysis", []) if can_overview else []
    analysis_file = analysis_items[0]["filename"] if analysis_items else ""

    overview_data: dict[str, Any] = {}
    if can_overview:
        pending_high = None
        hold_count = None
        open_count = None
        coverage_open = None
        up_no_down_open = None
        if analysis_file:
            try:
                path = BATCH["resolve_excel_path"](_workspace_dir(), analysis_file)
                payload = BATCH["load_analysis_payload"](path, _workspace_dir())
                pending_high = payload.get("pending_high")
                hold_count = payload.get("hold_count")
                open_count = payload.get("open_count")
                actions = payload.get("actions") or []
                coverage_open = sum(
                    1
                    for row in actions
                    if row.get("status") == "open" and str(row.get("类别") or "") == "环境覆盖"
                )
                up_no_down_open = sum(
                    1
                    for row in actions
                    if row.get("status") == "open" and str(row.get("类别") or "") == "上游无下游"
                )
            except Exception:  # noqa: BLE001
                pending_high = None
        policy = BATCH["load_policy"](NEW_DIR)
        overview_data = {
            "pending_high": pending_high,
            "hold_count": hold_count,
            "open_count": open_count,
            "coverage_open": coverage_open,
            "up_no_down_open": up_no_down_open,
            "analysis_missing": not bool(analysis_file),
            "analysis_file": analysis_file,
            "policy": {**policy, "summary": BATCH["policy_summary_text"](policy)},
        }

    jobs: list[dict[str, Any]] = []
    if can_agent:
        import agent_jobs

        try:
            owner_user_id, include_all = _agent_owner_scope()
            jobs = agent_jobs.STORE.list_summaries(
                status="active",
                limit=100,
                owner_user_id=owner_user_id,
                include_all=include_all,
            )
        except Exception:  # noqa: BLE001
            jobs = []
    env_pack = _load_env_sites()
    env_status = []
    for key in env_pack.get("available") or []:
        site = (env_pack.get("sites") or {}).get(key) or {}
        if not site:
            continue
        env_status.append(
            {
                "env": key,
                "cluster": BATCH["cluster_label"](key),
                "has_totp_secret": bool(site.get("has_totp_secret")),
                "session_ready": bool(
                    BATCH["session_cache_alive"](
                        site.get("base_url") or "",
                        username=str(site.get("username") or ""),
                        password=str(site.get("password") or ""),
                        access_token=str(site.get("access_token") or ""),
                    )
                ),
                "auth_mode": site.get("auth_mode") or "password",
                "base_url": site.get("base_url") or "",
                "host": BATCH["public_host"](site.get("base_url") or ""),
            }
        )
    last_summary = summary_items[0] if summary_items else None
    last_upstream = upstream_items[0] if upstream_items else None
    last_bill = _artifact_by_kinds(artifacts, ("bill_combined", "bill", "bill_azure")) if can_bill else None
    data: dict[str, Any] = {
        "latest_artifacts": artifacts,
        "env_sites": env_status,
    }
    if can_summary:
        data.update(
            {
                "last_summary_at": (last_summary or {}).get("created_at") or "",
                "last_summary_file": (last_summary or {}).get("filename") or "",
            }
        )
    if can_upstream:
        data.update(
            {
                "last_upstream_at": (last_upstream or {}).get("created_at") or "",
                "last_upstream_file": (last_upstream or {}).get("filename") or "",
            }
        )
    if can_bill:
        data.update(
            {
                "last_bill_at": (last_bill or {}).get("created_at") or "",
                "last_bill_file": (last_bill or {}).get("filename") or "",
            }
        )
    if can_agent:
        data.update(
            {
                "active_jobs": len(jobs),
                "active_job_list": [_workspace_job_item(j) for j in jobs],
            }
        )
    data.update(overview_data)
    return jsonify(
        {
            "success": True,
            "data": data,
        }
    )


@app.post("/api/workspace/auth")
def api_workspace_auth():
    """工作台全局认证：按 env/sites.json 已配置站点登录并写入会话缓存。"""
    _ensure_batch()
    env_pack = _load_env_sites()
    if not env_pack.get("configured"):
        return jsonify({"success": False, "message": "未配置 env/sites.json"}), 400
    body = request.get_json(silent=True) or {}
    otp_by_env: dict[str, str] = {}
    for item in body.get("sites") or []:
        if not isinstance(item, dict):
            continue
        env = str(item.get("env") or "").strip().lower()
        code = str(item.get("otp_code") or item.get("verification_code") or "").strip()
        if env and code:
            otp_by_env[env] = code
    raw_sites: list[dict[str, Any]] = []
    for key in env_pack.get("available") or []:
        site = dict((env_pack.get("sites") or {}).get(key) or {})
        if not site.get("base_url"):
            continue
        row = {**site, "env": key, "label": site.get("label") or key}
        if otp_by_env.get(key):
            row["otp_code"] = otp_by_env[key]
        raw_sites.append(row)
    sites = _batch_parse_sites(raw_sites)
    if not sites:
        return jsonify({"success": False, "message": "没有可认证的站点"}), 400
    items = [BATCH["login_site_auth"](site) for site in sites]
    ready = sum(1 for it in items if it.get("session_ready"))
    need = sum(1 for it in items if it.get("needs_otp_prompt") and not it.get("session_ready"))
    failed = len(items) - ready - need
    ok = ready > 0 and failed == 0
    return jsonify(
        {
            "success": True,
            "message": (
                f"认证完成：已就绪 {ready} 个"
                + (f"，需临时验证码 {need} 个" if need else "")
                + (f"，失败 {failed} 个" if failed else "")
            ),
            "data": {"items": items, "ready": ready, "need_otp": need, "failed": failed, "ok": ok},
        }
    )


@app.get("/api/hygiene/actions")
def api_hygiene_actions():
    _ensure_batch()
    raw = request.args.get("file") or request.args.get("id") or ""
    try:
        if raw:
            path = BATCH["resolve_excel_path"](_workspace_dir(), raw)
        elif _allow_latest():
            path = BATCH["latest_analysis_excel_path"](_workspace_dir())
            if not path:
                raise FileNotFoundError("尚未生成智能分析表")
        else:
            return jsonify({"success": False, "message": "请选择分析表，或传 allow_latest=1"}), 400
        payload = BATCH["load_analysis_payload"](path, _workspace_dir())
    except FileNotFoundError as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    payload["policy"] = BATCH["load_policy"](NEW_DIR)
    payload["policy_summary"] = BATCH["policy_summary_text"](payload["policy"])
    return jsonify({"success": True, "data": payload})


def _hygiene_env_body(env: str, body: dict[str, Any]) -> dict[str, Any]:
    env_pack = _load_env_sites()
    site = dict((env_pack.get("sites") or {}).get(env) or {})
    overlay = {}
    for item in body.get("sites") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("env") or "").strip().lower() == env:
            overlay = item
            break
    merged = {**site, **{k: v for k, v in overlay.items() if v not in (None, "")}}
    merged["env"] = env
    return merged


def _hygiene_status_request(body: dict[str, Any], action: str):
    path = BATCH["resolve_excel_path"](_workspace_dir(), body.get("file") or body.get("id") or "")
    payload = BATCH["load_analysis_payload"](path, _workspace_dir())
    if action == "enable":
        selected = BATCH["select_enable_actions"](payload, body.get("keys"))
        preview = BATCH["preview_enable_from_actions"](selected)
        if not any(preview.get("channel_count", {}).values()) and not any(preview.get("token_count", {}).values()):
            raise ValueError("所选记录没有可重新启用的渠道或令牌")
    else:
        selected = BATCH["select_actions"](payload, body.get("keys"))
        preview = BATCH["preview_disable_from_actions"](
            selected,
            force_hold=bool(body.get("force_hold") or body.get("force")),
        )
    return path, selected, preview


def _hygiene_preview_status(action: str):
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    try:
        path, selected, preview = _hygiene_status_request(body, action)
    except FileNotFoundError as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    return jsonify({"success": True, "data": {**preview, "filename": path.name, "keys": [r.get("key") for r in selected]}})


@app.post("/api/hygiene/preview-disable")
def api_hygiene_preview_disable():
    return _hygiene_preview_status("disable")


@app.post("/api/hygiene/preview-enable")
def api_hygiene_preview_enable():
    return _hygiene_preview_status("enable")


def _hygiene_confirm_status(action: str):
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    dry_run = bool(body.get("dry_run", False))
    try:
        path, selected, preview = _hygiene_status_request(body, action)
    except FileNotFoundError as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400

    results: dict[str, Any] = {}
    failed = False
    for env in ("test", "uat", "prod"):
        ch_text = str((preview.get("channels") or {}).get(env) or "").strip()
        tk_text = str((preview.get("tokens") or {}).get(env) or "").strip()
        if not ch_text and not tk_text:
            continue
        conn = _hygiene_env_body(env, body)
        base_url = _parse_base_url(conn.get("base_url") or "")
        if not base_url:
            results[env] = {"success": False, "message": f"{env} 未配置站点地址"}
            failed = True
            continue
        try:
            auth = _parse_auth({**conn, "base_url": base_url})
            env_result: dict[str, Any] = {"success": True, "channels": None, "tokens": None}
            if ch_text:
                ch = BATCH["run_channel_batch_status"](
                    base_url=base_url,
                    auth=auth,
                    action=action,
                    dry_run=dry_run,
                    match_mode="name",
                    batch_text=ch_text,
                )
                env_result["channels"] = {
                    "matched": ch.matched_count,
                    "updated": getattr(ch, "updated_count", 0),
                    "failed": ch.failed_count,
                    "skipped": ch.skipped_count,
                    "items": ch.items,
                    "dry_run": ch.dry_run,
                }
                if ch.failed_count:
                    failed = True
                    env_result["success"] = False
            if tk_text:
                tk = BATCH["run_token_batch_status"](
                    base_url=base_url,
                    batch_text=tk_text,
                    auth=auth,
                    action=action,
                    dry_run=dry_run,
                )
                env_result["tokens"] = {
                    "matched": tk.matched_count,
                    "updated": getattr(tk, "updated_count", 0),
                    "failed": tk.failed_count,
                    "skipped": tk.skipped_count,
                    "items": tk.items,
                    "dry_run": tk.dry_run,
                }
                if tk.failed_count:
                    failed = True
                    env_result["success"] = False
            results[env] = env_result
        except Exception as exc:  # noqa: BLE001
            failed = True
            results[env] = {"success": False, "message": _user_facing_error(exc)}

    if not dry_run and not failed:
        if action == "enable":
            enabled_keys = {str(key) for key in preview.get("action_keys") or []}
            enabled_rows = [row for row in selected if str(row.get("key") or "") in enabled_keys]
            BATCH["mark_actions_enabled"](_workspace_dir(), path.name, enabled_rows)
        else:
            BATCH["mark_actions_done"](_workspace_dir(), path.name, [str(r.get("key")) for r in selected if r.get("key")])

    if dry_run:
        message = "预启用完成，请确认清单" if action == "enable" else "预禁用完成，请确认清单"
    elif failed:
        message = _hygiene_failure_message(results)
    else:
        message = "已重新启用并更新处理记录" if action == "enable" else "已禁用并记入处理记录"

    return jsonify(
        {
            "success": not failed,
            "message": message,
            "data": {"preview": preview, "results": results, "dry_run": dry_run, "filename": path.name, "action": action},
        }
    )


def _hygiene_failure_message(results: dict[str, Any]) -> str:
    details: list[str] = []
    for env, result in results.items():
        env_label = env.upper()
        if result.get("message"):
            details.append(f"{env_label}：{result['message']}")
        for kind, label in (("channels", "渠道"), ("tokens", "令牌")):
            pack = result.get(kind) or {}
            for item in pack.get("items") or []:
                if item.get("success") is not False:
                    continue
                name = str(item.get("name") or item.get("target_id") or "未知项")
                details.append(f"{env_label} {label} {name}：{item.get('message') or '操作失败'}")
    if not details:
        return "部分环境失败"
    visible = details[:6]
    if len(details) > len(visible):
        visible.append(f"另有 {len(details) - len(visible)} 项失败")
    return f"部分环境失败：{'；'.join(visible)}"


@app.post("/api/hygiene/confirm-disable")
def api_hygiene_confirm_disable():
    return _hygiene_confirm_status("disable")


@app.post("/api/hygiene/confirm-enable")
def api_hygiene_confirm_enable():
    return _hygiene_confirm_status("enable")


@app.get("/api/llm-presets")
def llm_presets():
    with _LIB_MODE_GUARD.shared("agent", ensure_fn=_ensure_agent_loaded):
        llm_client = importlib.import_module("lib.llm_client")
        presets = llm_client.list_provider_presets()
    file_config = _load_llm_config()
    return jsonify({"success": True, "data": {"presets": presets, "defaults": _public_llm_config(file_config)}})


@app.post("/api/extract")
def api_extract():
    _prepare_agent()
    body = request.get_json(silent=True) or {}
    raw_text = str(body.get("raw_text", "")).strip()
    # 兼容：extract_mode=token 时走令牌提取
    extract_mode = str(body.get("extract_mode") or body.get("mode") or "channel").strip().lower()
    if extract_mode in {"token", "tokens", "令牌"}:
        result = extract_tokens(raw_text)
        return jsonify(result.to_dict())

    use_llm = bool(body.get("use_llm", False))

    llm_config = _merge_llm_config(body)

    if "require_key" in body:
        require_key = bool(body.get("require_key"))
    else:
        require_key = not bool(body.get("for_update"))

    result = extract_channels(
        raw_text,
        use_llm=use_llm,
        llm_config=llm_config,
        require_key=require_key,
    )

    payload = {
        "success": result.success,
        "message": result.message,
        "mode": result.mode,
        "count": result.count,
        "channel_line": result.channel_line,
        "channel_lines": result.channel_lines,
        "fields": result.summary,
        "llm": {
            "enabled": result.llm.enabled,
            "configured": result.llm.configured,
            "invoked": result.llm.invoked,
            "success": result.llm.success,
            "provider": result.llm.provider,
            "model": result.llm.model,
            "items_invoked": result.llm.items_invoked,
            "items_succeeded": result.llm.items_succeeded,
            "items_failed": result.llm.items_failed,
            "filled_fields": result.llm.filled_fields,
            "errors": result.llm.errors,
        },
        "items": [
            {
                "index": item.index,
                "success": item.success,
                "message": item.message,
                "channel_line": item.channel_line,
                "fields": item.summary,
                "sources": item.fields.sources,
                "warnings": item.fields.warnings,
                "confidence": round(item.fields.confidence, 2),
                "llm_invoked": item.fields.llm_invoked,
                "llm_success": item.fields.llm_success,
                "llm_provider": item.fields.llm_provider,
                "llm_model": item.fields.llm_model,
                "llm_filled": item.fields.llm_filled,
                "llm_error": item.fields.llm_error,
            }
            for item in result.items
        ],
        "sources": result.fields.sources,
        "warnings": result.fields.warnings,
        "confidence": round(result.fields.confidence, 2),
    }
    status = 200
    if use_llm and not result.success and result.mode == "llm_failed":
        status = 400
    return jsonify(payload), status


@app.post("/api/extract-token")
def api_extract_token():
    """令牌智能提取：多行杂乱输入 → 令牌名\\t分组\\t模型列表。"""
    _prepare_agent()
    body = request.get_json(silent=True) or {}
    raw_text = str(body.get("raw_text", "")).strip()
    result = extract_tokens(raw_text)
    return jsonify(result.to_dict())


def _merge_llm_config(body: dict) -> dict:
    provider = str(body.get("llm_provider") or body.get("provider") or "").strip()
    llm_override = {
        "api_base": str(body.get("llm_api_base") or body.get("api_base") or "").strip(),
        "api_key": str(body.get("llm_api_key") or body.get("api_key") or "").strip(),
        "model": str(body.get("llm_model") or body.get("model") or "").strip() or "gpt-4o-mini",
        "provider": provider,
    }
    file_config = _load_llm_config()
    file_api_base = str(file_config.get("api_base") or "").strip().rstrip("/")
    requested_api_base = llm_override["api_base"].rstrip("/")
    use_file_key = not requested_api_base or (file_api_base and requested_api_base == file_api_base)
    return {
        "api_base": llm_override["api_base"] or file_config.get("api_base", ""),
        "api_key": llm_override["api_key"] or (file_config.get("api_key", "") if use_file_key else ""),
        "model": llm_override["model"] or file_config.get("model", "gpt-4o-mini"),
        "provider": llm_override["provider"] or file_config.get("provider", ""),
        "timeout": file_config.get("timeout", 60),
    }


def _merge_agent_connection(connection: dict) -> dict:
    file_batch = _load_batch_config()
    base_url = _parse_base_url(connection.get("base_url") or file_batch.get("base_url") or "")
    file_base_url = _parse_base_url(file_batch.get("base_url") or "")
    use_file_auth = bool(file_batch) and (not base_url or base_url == file_base_url)
    defaults = file_batch if use_file_auth else {}
    auth_mode = str(connection.get("auth_mode") or "").strip().lower()
    password = connection.get("password") if connection.get("password") not in (None, "") else defaults.get("password", "")
    access_token = str(connection.get("access_token") or defaults.get("access_token") or "").strip()
    if auth_mode == "password":
        access_token = ""
    elif auth_mode in {"token", "access_token"}:
        password = ""
    merged = {
        "base_url": base_url,
        "username": str(connection.get("username") or defaults.get("username") or "").strip(),
        "password": password,
        "access_token": access_token,
        "user_id": connection.get("user_id") if connection.get("user_id") not in (None, "") else defaults.get("user_id"),
        "default_key": str(connection.get("default_key") or defaults.get("default_key") or "").strip(),
        "otp_code": str(connection.get("otp_code") or connection.get("verification_code") or "").strip(),
        "totp_secret": str(connection.get("totp_secret") or connection.get("otp_secret") or "").strip(),
    }
    if connection.get("verify_ssl") is not None:
        merged["verify_ssl"] = BATCH["coerce_verify_ssl"](connection.get("verify_ssl"), True)
    elif defaults.get("verify_ssl") is not None:
        merged["verify_ssl"] = BATCH["coerce_verify_ssl"](defaults.get("verify_ssl"), True)
    _ensure_batch()
    enriched = BATCH["enrich_auth_from_env"](
        merged,
        base_url=merged.get("base_url") or "",
        user_id=_current_user_id(),
    )
    if auth_mode == "password":
        enriched["access_token"] = ""
    elif auth_mode in {"token", "access_token"}:
        enriched["password"] = ""
    return enriched


def _enrich_agent_sites(sites: list) -> list[dict[str, Any]]:
    """汇总站点未填的密码 / TOTP 从 env/sites.json 补齐。"""
    _ensure_batch()
    parsed = _batch_parse_sites(sites or [])
    out: list[dict[str, Any]] = []
    for site in parsed:
        row: dict[str, Any] = {
            "base_url": site.base_url,
            "username": site.username,
            "password": site.password,
            "env": site.env,
            "label": site.label,
            "otp_code": site.otp_code,
            "totp_secret": site.totp_secret,
            "access_token": site.access_token,
            "verify_ssl": site.verify_ssl,
        }
        if site.user_id not in (None, 0):
            row["user_id"] = site.user_id
        out.append(row)
    return out


def _enrich_job_from_env(job: Any) -> None:
    job.connection = _merge_agent_connection(job.connection or {})
    if isinstance(job.sites, list) and job.sites:
        job.sites = _enrich_agent_sites(job.sites)


def _agent_collect_upstream(project_dir: Path, *, user_id: int | None = None) -> dict[str, Any]:
    """智能体⑤：一键采集火山 + Azure，写入上游汇总表。无凭证/无数据则跳过。"""
    _ensure_batch()
    volc_stats, volc_err = _run_volc_collect({}, project_dir=project_dir, user_id=user_id)
    azure_stats, azure_err = _run_azure_collect({}, user_id=user_id)
    volc_rows = list(getattr(volc_stats, "rows", None) or []) if volc_stats is not None else []
    azure_rows = list(getattr(azure_stats, "rows", None) or []) if azure_stats is not None else []
    if not volc_rows and not azure_rows:
        parts: list[str] = []
        if volc_err:
            parts.append(f"火山：{volc_err}")
        elif volc_stats is not None:
            extra = "；".join((volc_stats.errors or [])[:3])
            parts.append("火山未采集到接入点" + (f"（{extra}）" if extra else ""))
        if azure_err:
            parts.append(f"Azure：{azure_err}")
        elif azure_stats is not None:
            extra = "；".join((azure_stats.errors or [])[:3])
            parts.append("Azure 未采集到部署" + (f"（{extra}）" if extra else ""))
        detail = "；".join(parts) if parts else "未采集到任何上游数据"
        return {
            "ok": False,
            "skipped": True,
            "message": f"未配置上游凭证或未采到数据，跳过⑤：{detail}",
            "volc_error": volc_err,
            "azure_error": azure_err,
        }

    excel_path = BATCH["build_combined_upstream_path"](project_dir)
    BATCH["save_combined_upstream_workbook"](excel_path, volc_rows, azure_rows)
    rel = _rel_to_root(excel_path)
    warnings: list[str] = []
    if volc_err:
        warnings.append(f"火山未写入数据：{volc_err}")
    if azure_err:
        warnings.append(f"Azure 未写入数据：{azure_err}")
    if volc_stats is not None:
        warnings.extend(list(volc_stats.errors or []))
    if azure_stats is not None:
        warnings.extend(list(azure_stats.errors or []))
    volc_ok = volc_stats is not None and not volc_err and getattr(volc_stats, "projects_failed", 0) == 0
    azure_ok = (
        azure_stats is not None
        and not azure_err
        and getattr(azure_stats, "accounts_failed", 0) == 0
        and getattr(azure_stats, "subscriptions_failed", 0) == 0
    )
    ok = volc_ok and azure_ok
    volc_n = len(volc_rows)
    azure_n = len(azure_rows)
    msg = f"已写入 {rel}：火山云 {volc_n} 行，Azure OpenAI {azure_n} 行"
    if warnings:
        msg += f"；附带警告 {len(warnings)} 条"
    return {
        "ok": ok,
        "skipped": False,
        "message": msg,
        "file": rel,
        "filename": excel_path.name,
        "volc_rows": volc_n,
        "azure_rows": azure_n,
        "warnings": warnings,
        "volc_error": volc_err,
        "azure_error": azure_err,
    }


def _agent_build_overview(project_dir: Path) -> dict[str, Any]:
    """智能体⑥：从已有③⑤文件生成总览，不拉渠道明文密钥。"""
    _ensure_batch()
    gw = BATCH["resolve_gateway_source"](project_dir)
    volc_rows = BATCH["resolve_volc_rows"](project_dir)
    azure_rows = BATCH["resolve_azure_rows"](project_dir)
    if not gw and not volc_rows and not azure_rows:
        return {
            "ok": False,
            "skipped": True,
            "message": "当前用户 Excel 目录中没有③网关汇总或⑤上游文件，跳过⑥总览。请先跑③汇总或⑤采集。",
        }
    dest = BATCH["build_overview_path"](project_dir)
    BATCH["save_overview_workbook"](
        dest,
        gateway_path=gw,
        volc_rows=volc_rows,
        azure_rows=azure_rows,
    )
    stats = BATCH["overview_workbook_stats"](dest)
    rel = _rel_to_root(dest)
    parts: list[str] = []
    if gw:
        parts.append(f"网关 {gw.name}")
    if volc_rows:
        parts.append(f"火山 {len(volc_rows)} 行")
    if azure_rows:
        parts.append(f"Azure {len(azure_rows)} 行")
    return {
        "ok": True,
        "skipped": False,
        "message": f"已写入 {rel}（" + "，".join(parts) + "；不含渠道明文密钥）",
        "file": rel,
        "filename": dest.name,
        "summary": stats,
        "warnings": [],
    }


def _agent_run_analysis(project_dir: Path) -> dict[str, Any]:
    """智能体：读最新总览写智能分析表。无总览则跳过。"""
    _ensure_batch()
    try:
        saved, payload = BATCH["run_overview_analysis"](project_dir)
    except FileNotFoundError:
        return {
            "ok": False,
            "skipped": True,
            "message": "未找到一表总览，跳过智能分析。请先勾选⑥总览，或到⑥页生成总览表。",
        }
    stats = payload.get("stats") or {}
    rel = _rel_to_root(saved)
    if stats.get("balance_file"):
        bal_note = (
            f"，渠道余额 {stats.get('balance_file')}"
            f"：不用 {stats.get('balance_unused') or 0} 条"
            f"、不常用 {stats.get('balance_uncommon') or 0} 条"
        )
    else:
        bal_note = "（未找到渠道余额表，用量未识别；请先在③导出余额）"
    msg = (
        f"已写入 {rel}：高优先级 {stats.get('high') or 0} 条"
        f"，建议处置 {stats.get('actions') or 0} 条"
        f"，已禁用建议 {stats.get('disabled_actions') or 0} 条"
        f"，下游无上游 {stats.get('down_no_up') or 0} 条"
        f"，上游无下游 {stats.get('up_no_down') or 0} 条"
        f"{bal_note}"
    )
    return {
        "ok": True,
        "skipped": False,
        "message": msg,
        "file": rel,
        "filename": saved.name,
        "stats": stats,
        "warnings": [],
    }


def _agent_has_standalone_work(opts: dict) -> bool:
    if opts.get("run_token_export") and not opts.get("run_extract", True):
        return True
    return bool(
        opts.get("run_summary")
        or opts.get("run_upstream")
        or opts.get("run_overview")
        or opts.get("run_analyze")
    )


def _agent_options(options: dict, *, require_confirm_default: bool) -> dict:
    return {
        "run_extract": bool(options.get("run_extract", True)),
        "run_batch": bool(options.get("run_batch", True)),
        "run_token": bool(options.get("run_token", False)),
        "run_token_export": bool(options.get("run_token_export", False)),
        "run_summary": bool(options.get("run_summary", True)),
        "run_upstream": bool(options.get("run_upstream", False)),
        "run_overview": bool(options.get("run_overview", False)),
        "run_analyze": bool(options.get("run_analyze", False)),
        "dry_run": bool(options.get("dry_run", False)),
        "use_llm_plan": bool(options.get("use_llm_plan", True)),
        "require_confirm": bool(options.get("require_confirm", require_confirm_default)),
        "token_usernames": str(options.get("token_usernames") or "").strip(),
    }


def _load_agent_job_deps(project_dir: Path = NEW_DIR, *, user_id: int | None = None):
    """返回按次重载的 agent/batch 调用包装，避免后台线程执行时 lib 被其它请求替换。"""

    def extract_fn(raw_text: str, *, use_llm: bool = True, llm_config: dict | None = None):
        with _LIB_MODE_GUARD.shared("agent", ensure_fn=_ensure_agent_loaded):
            mod = importlib.import_module("lib.channel_extractor")
            return mod.extract_channels(raw_text, use_llm=use_llm, llm_config=llm_config)

    def plan_fn(context, **kwargs):
        with _LIB_MODE_GUARD.shared("agent", ensure_fn=_ensure_agent_loaded):
            mod = importlib.import_module("lib.pipeline_llm")
            return mod.plan_pipeline(context, **kwargs)

    def _batch_get(name: str):
        def _call(*args, **kwargs):
            with _LIB_MODE_GUARD.shared("batch", ensure_fn=_ensure_batch_loaded):
                op = BATCH[name]
                if callable(op):
                    return op(*args, **kwargs)
                return op

        return _call

    def _agent_locked_op(fn):
        def _call(project_dir):
            with _LIB_MODE_GUARD.shared("batch", ensure_fn=_ensure_batch_loaded):
                return fn(project_dir)

        return _call

    batch_snapshot = {
        "normalize_na_base_url": _batch_get("normalize_na_base_url"),
        "run_agent_preflight": _batch_get("run_agent_preflight"),
        "run_batch_create": _batch_get("run_batch_create"),
        "run_token_batch_create": _batch_get("run_token_batch_create"),
        "build_token_batch_text": _batch_get("build_token_batch_text"),
        "export_all_tokens_text": _batch_get("export_all_tokens_text"),
        "parse_summary_sites": _batch_get("parse_summary_sites"),
        "run_data_summary_collect": _batch_get("run_data_summary_collect"),
        "default_excel_path": _batch_get("default_excel_path"),
        "agent_collect_upstream": _agent_locked_op(lambda _project_dir: _agent_collect_upstream(_project_dir, user_id=user_id)),
        "agent_build_overview": _agent_locked_op(_agent_build_overview),
        "agent_run_analysis": _agent_locked_op(_agent_run_analysis),
    }
    return extract_fn, plan_fn, batch_snapshot, project_dir


def _start_agent_job_thread(job, *, start_from: str | None = None):
    import agent_jobs

    project_dir = _workspace_dir(job.owner_user_id)
    return agent_jobs.start_job_thread(
        job.id,
        lambda: _load_agent_job_deps(project_dir, user_id=job.owner_user_id),
        start_from=start_from,
    )


def _agent_owner_scope() -> tuple[int | None, bool]:
    user = IDENTITY.current_user()
    if not user or getattr(user, "id", None) is None:
        return None, False
    return int(user.id), user.role == ROLE_SUPERADMIN


def _get_agent_job_for_request(job_id: str):
    import agent_jobs

    owner_user_id, include_all = _agent_owner_scope()
    return agent_jobs.STORE.get_for_owner(
        job_id,
        owner_user_id=owner_user_id,
        include_all=include_all,
    )


def _create_agent_job_from_body(body: dict, *, require_confirm_default: bool):
    import agent_jobs

    owner_user_id, _include_all = _agent_owner_scope()
    if owner_user_id is None:
        raise ValueError("请先登录")
    raw_text = str(body.get("raw_text") or "").strip()
    goal = str(body.get("goal") or "").strip()
    options = body.get("options") or {}
    connection = body.get("connection") or {}
    sites = body.get("sites") or []
    llm_config = _merge_llm_config(body)
    merged_conn = _merge_agent_connection(connection if isinstance(connection, dict) else {})
    normalized_options = _agent_options(options, require_confirm_default=require_confirm_default)
    site_input = _merge_overview_sites({"sites": sites}) if normalized_options["run_summary"] else sites
    merged_sites = _enrich_agent_sites(site_input) if isinstance(site_input, list) else []

    if not raw_text and not merged_sites:
        # 仅汇总、导出令牌、⑤上游、⑥总览/分析时允许无原文/站点
        opts = options if isinstance(options, dict) else {}
        if not _agent_has_standalone_work(opts):
            raise ValueError("请提供原始文本（提取）或汇总站点列表")
    needs_llm = normalized_options["run_extract"] or normalized_options["use_llm_plan"]
    if needs_llm and not llm_config.get("api_base"):
        raise ValueError("智能体需要配置 LLM API 地址（用于规划与提取）")

    return agent_jobs.STORE.create(
        scenario=str(body.get("scenario") or "custom"),
        goal=goal,
        raw_text=raw_text,
        connection=merged_conn,
        sites=merged_sites,
        options=normalized_options,
        llm_config=llm_config,
        channel_lines=str(body.get("channel_lines") or ""),
        owner_user_id=owner_user_id,
    )


@app.get("/api/agent/jobs")
def api_agent_jobs_list():
    import agent_jobs

    try:
        limit = int(request.args.get("limit") or 30)
    except (TypeError, ValueError):
        return jsonify({"success": False, "message": "limit 必须是整数"}), 400
    owner_user_id, include_all = _agent_owner_scope()
    items = agent_jobs.STORE.list_summaries(
        status=str(request.args.get("status") or ""),
        search=str(request.args.get("search") or request.args.get("q") or ""),
        limit=limit,
        owner_user_id=owner_user_id,
        include_all=include_all,
    )
    return jsonify({"success": True, "jobs": items, "items": items, "count": len(items)})


@app.post("/api/agent/jobs")
def api_agent_jobs_create():
    """创建异步智能体任务；auto_start 默认 true。"""
    import agent_jobs

    body = request.get_json(silent=True) or {}
    try:
        job = _create_agent_job_from_body(body, require_confirm_default=True)
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400

    auto_start = bool(body.get("auto_start", True))
    if auto_start:
        _start_agent_job_thread(job)
    return jsonify({"success": True, "job_id": job.id, "job": job.to_dict()}), 201


@app.get("/api/agent/jobs/<job_id>")
def api_agent_jobs_get(job_id: str):
    import agent_jobs

    job = _get_agent_job_for_request(job_id)
    if not job:
        return jsonify({"success": False, "message": "任务不存在"}), 404
    return jsonify({"success": True, "job": job.to_dict()})


@app.post("/api/agent/jobs/<job_id>/preflight")
def api_agent_jobs_preflight(job_id: str):
    import agent_jobs
    from pipeline_runner import _build_auth

    job = _get_agent_job_for_request(job_id)
    if not job:
        return jsonify({"success": False, "message": "任务不存在"}), 404
    body = request.get_json(silent=True) or {}
    conn = body.get("connection") if isinstance(body.get("connection"), dict) else None
    sites = body.get("sites") if isinstance(body.get("sites"), list) else None
    if conn or sites or body.get("otp_code"):
        agent_jobs.apply_auth_refresh(
            job,
            otp_code=str(body.get("otp_code") or ""),
            connection=conn,
            sites=sites,
        )
    _enrich_job_from_env(job)
    lines = str(body.get("channel_lines") if body.get("channel_lines") is not None else job.channel_lines or "")
    try:
        base_url = BATCH["normalize_na_base_url"](str(job.connection.get("base_url") or "").strip())
        if not base_url:
            return jsonify({"success": False, "message": "缺少 New API 地址"}), 400
        result = BATCH["run_agent_preflight"](
            base_url=base_url,
            batch_text=lines,
            default_key=str(job.connection.get("default_key") or ""),
            auth=_build_auth(job.connection),
        )
    except (ValueError, RuntimeError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    return jsonify({"success": True, "preflight": result})


@app.get("/api/agent/jobs/<job_id>/artifacts/<kind>/download")
def api_agent_job_artifact_download(job_id: str, kind: str):
    import agent_jobs

    job = _get_agent_job_for_request(job_id)
    if not job:
        return jsonify({"success": False, "message": "任务不存在"}), 404
    requested_kind = "analysis" if kind == "analyze" else str(kind or "").strip().lower()
    step_id = {value: key for key, value in agent_jobs.ARTIFACT_STEP_KINDS.items()}.get(requested_kind)
    if not step_id:
        return jsonify({"success": False, "message": "不支持的智能体产物类型"}), 400
    requested_file = str(request.args.get("file") or "").strip().replace("\\", "/")
    candidates = []
    for step in job.steps:
        data = step.get("data") or {}
        file = str(data.get("file") or "").strip().replace("\\", "/")
        if step.get("id") != step_id or not file or step.get("status") not in ("ok", "warn"):
            continue
        if requested_file and file != requested_file and file.rsplit("/", 1)[-1] != requested_file.rsplit("/", 1)[-1]:
            continue
        candidates.append(file)
    if not candidates:
        return jsonify({"success": False, "message": "该任务没有匹配的产物"}), 404
    try:
        excel_path = BATCH["resolve_excel_path"](_workspace_dir(job.owner_user_id), candidates[-1])
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    actual_kind = BATCH["artifact_kind_for_filename"](_workspace_dir(), excel_path.name)
    required_feature = artifact_feature(actual_kind)
    if actual_kind != requested_kind:
        return jsonify({"success": False, "message": "产物类型与任务记录不一致"}), 404
    if not required_feature or not IDENTITY.has_feature(required_feature):
        return jsonify({"success": False, "message": "当前角色无权下载该产物", "code": "FORBIDDEN"}), 403
    return _send_excel_attachment(excel_path)


@app.get("/api/agent/jobs/<job_id>/events")
def api_agent_jobs_events(job_id: str):
    """SSE：逐步推送 step/status/log/error/done。"""
    import agent_jobs
    import json as _json

    job = _get_agent_job_for_request(job_id)
    if not job:
        return jsonify({"success": False, "message": "任务不存在"}), 404

    after = int(request.args.get("after") or 0)

    def stream():
        idx = after
        idle_rounds = 0
        while True:
            events = agent_jobs.STORE.wait_events(job, idx, timeout=12.0)
            if events:
                idle_rounds = 0
                for ev in events:
                    payload = {"type": ev.type, "ts": ev.ts, "data": ev.data, "index": idx}
                    yield f"event: {ev.type}\ndata: {_json.dumps(payload, ensure_ascii=False)}\n\n"
                    idx += 1
                    if ev.type == "done":
                        return
            else:
                idle_rounds += 1
                yield f"event: ping\ndata: {_json.dumps({'ts': time.time()})}\n\n"
                if job.status in agent_jobs.TERMINAL and idx >= len(job.events):
                    yield f"event: done\ndata: {_json.dumps({'type': 'done', 'data': {'status': job.status}})}\n\n"
                    return
                if idle_rounds > 60:
                    return

    return Response(
        stream(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


@app.patch("/api/agent/jobs/<job_id>/plan")
def api_agent_jobs_patch_plan(job_id: str):
    import agent_jobs

    if not _get_agent_job_for_request(job_id):
        return jsonify({"success": False, "message": "任务不存在"}), 404
    body = request.get_json(silent=True) or {}
    try:
        job = agent_jobs.patch_plan(job_id, body)
    except RuntimeError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    if not job:
        return jsonify({"success": False, "message": "任务不存在"}), 404
    _enrich_job_from_env(job)
    return jsonify({"success": True, "job": job.to_dict()})


@app.post("/api/agent/jobs/<job_id>/confirm")
def api_agent_jobs_confirm(job_id: str):
    import agent_jobs

    if not _get_agent_job_for_request(job_id):
        return jsonify({"success": False, "message": "任务不存在"}), 404
    body = request.get_json(silent=True) or {}
    lines = body.get("channel_lines")
    conn = body.get("connection") if isinstance(body.get("connection"), dict) else None
    sites = body.get("sites") if isinstance(body.get("sites"), list) else None
    job = agent_jobs.confirm_job(
        job_id,
        None if lines is None else str(lines),
        otp_code=str(body.get("otp_code") or ""),
        connection=conn,
        sites=sites,
    )
    if not job:
        return jsonify({"success": False, "message": "任务不存在"}), 404
    _enrich_job_from_env(job)
    auto_resume = bool(body.get("auto_resume", False))
    if auto_resume and job.confirmed and job.status == "waiting_confirm":
        job.cancel_requested = False
        _start_agent_job_thread(job, start_from=job.checkpoint or "batch")
    return jsonify({"success": True, "job": job.to_dict()})


@app.post("/api/agent/jobs/<job_id>/start")
def api_agent_jobs_start(job_id: str):
    import agent_jobs

    job = _get_agent_job_for_request(job_id)
    if not job:
        return jsonify({"success": False, "message": "任务不存在"}), 404
    if job.status in ("running", "planning"):
        return jsonify({"success": False, "message": "任务已在执行"}), 400
    if job.status in agent_jobs.TERMINAL and job.status != "cancelled":
        if job.status == "succeeded":
            return jsonify({"success": False, "message": "任务已成功结束，请创建新任务或 retry"}), 400
    body = request.get_json(silent=True) or {}
    start_from = str(body.get("start_from") or job.checkpoint or "").strip()
    if job.status in ("failed", "cancelled"):
        return jsonify({"success": False, "message": "请先调用 /retry 再 start"}), 400
    job.cancel_requested = False
    if job.status == "waiting_confirm" and not job.confirmed:
        return jsonify({"success": False, "message": "请先 confirm 渠道行"}), 400
    _start_agent_job_thread(job, start_from=start_from)
    return jsonify({"success": True, "job": job.to_dict()})


@app.post("/api/agent/jobs/<job_id>/cancel")
def api_agent_jobs_cancel(job_id: str):
    import agent_jobs

    if not _get_agent_job_for_request(job_id):
        return jsonify({"success": False, "message": "任务不存在"}), 404
    job = agent_jobs.request_cancel(job_id)
    if not job:
        return jsonify({"success": False, "message": "任务不存在"}), 404
    return jsonify({"success": True, "job": job.to_dict()})


@app.post("/api/agent/jobs/<job_id>/retry")
def api_agent_jobs_retry(job_id: str):
    import agent_jobs

    if not _get_agent_job_for_request(job_id):
        return jsonify({"success": False, "message": "任务不存在"}), 404
    try:
        job = agent_jobs.prepare_retry(job_id)
    except RuntimeError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    if not job:
        return jsonify({"success": False, "message": "任务不存在"}), 404
    body = request.get_json(silent=True) or {}
    conn = body.get("connection") if isinstance(body.get("connection"), dict) else None
    sites = body.get("sites") if isinstance(body.get("sites"), list) else None
    if body.get("otp_code") or conn or sites:
        agent_jobs.apply_auth_refresh(
            job,
            otp_code=str(body.get("otp_code") or ""),
            connection=conn,
            sites=sites,
        )
    _enrich_job_from_env(job)
    auto_start = bool(body.get("auto_start", True))
    if auto_start:
        _start_agent_job_thread(job, start_from=job.checkpoint)
    return jsonify({"success": True, "job": job.to_dict()})


@app.post("/api/agent/run")
def api_agent_run():
    """兼容旧接口：创建任务并同步等到终态（默认跳过人工门禁）。"""
    import agent_jobs
    import time as _time

    body = request.get_json(silent=True) or {}
    # 同步 API 默认不停在门禁，除非显式 require_confirm
    opts = dict(body.get("options") or {})
    if "require_confirm" not in opts:
        opts["require_confirm"] = False
    body = {**body, "options": opts}

    try:
        job = _create_agent_job_from_body(body, require_confirm_default=False)
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400

    _start_agent_job_thread(job)

    deadline = _time.time() + 600
    while _time.time() < deadline:
        if job.status in agent_jobs.TERMINAL:
            break
        if job.status == "waiting_confirm":
            # 同步模式若仍进入门禁，自动确认继续
            agent_jobs.confirm_job(job.id, job.channel_lines)
            _start_agent_job_thread(job, start_from=job.checkpoint or "batch")
        with job._cond:
            job._cond.wait(timeout=0.5)

    payload = dict(job.result or {})
    payload["success"] = job.status == "succeeded"
    payload["message"] = job.message or payload.get("message") or ""
    payload["steps"] = job.steps
    payload["channel_lines"] = job.channel_lines
    payload["token_lines"] = (job.result or {}).get("token_lines") or ""
    payload["token_export_text"] = (job.result or {}).get("token_export_text") or ""
    payload["plan"] = job.plan
    payload["job_id"] = job.id
    payload["job_status"] = job.status
    status = 200 if payload["success"] else 400
    return jsonify(payload), status


def _parse_base_url(raw: str) -> str:
    _ensure_batch()
    return BATCH["normalize_na_base_url"](str(raw or "").strip())


def _parse_auth(body: dict) -> dict:
    _ensure_batch()
    file_config = _load_batch_config()
    requested_base_url = _parse_base_url(body.get("base_url") or file_config.get("base_url") or "")
    file_base_url = _parse_base_url(file_config.get("base_url") or "")
    use_file_auth = bool(file_config) and (not requested_base_url or requested_base_url == file_base_url)
    defaults = file_config if use_file_auth else {}
    auth_mode = str(body.get("auth_mode") or "").strip().lower()
    verify_ssl_explicit = "verify_ssl" in body
    verify_ssl_value = body.get("verify_ssl") if verify_ssl_explicit else defaults.get("verify_ssl")
    verify_ssl = BATCH["coerce_verify_ssl"](verify_ssl_value, True) if verify_ssl_value is not None else None
    totp_secret = str(
        body.get("totp_secret") or body.get("otp_secret") or defaults.get("totp_secret") or defaults.get("otp_secret") or ""
    ).strip()
    password = body.get("password") if body.get("password") not in (None, "") else defaults.get("password", "")
    access_token = str(body.get("access_token") or defaults.get("access_token") or "").strip()
    if auth_mode == "password":
        access_token = ""
    elif auth_mode in {"token", "access_token"}:
        password = ""
    auth: dict[str, Any] = {
        "base_url": requested_base_url,
        "username": str(body.get("username") or defaults.get("username") or "").strip(),
        "password": password,
        "otp_code": str(body.get("otp_code") or body.get("verification_code") or "").strip(),
        "access_token": access_token,
        "user_id": body.get("user_id") if body.get("user_id") not in (None, "") else defaults.get("user_id"),
        "default_key": str(body.get("default_key") or defaults.get("default_key") or "").strip(),
    }
    if verify_ssl is not None:
        auth["verify_ssl"] = verify_ssl
    if totp_secret:
        auth["totp_secret"] = totp_secret
    auth = BATCH["enrich_auth_from_env"](
        auth,
        base_url=requested_base_url,
        user_id=_current_user_id(),
    )
    if auth_mode == "password":
        auth["access_token"] = ""
    elif auth_mode in {"token", "access_token"}:
        auth["password"] = ""
    access_token = str(auth.get("access_token") or "").strip()
    if access_token:
        user_id = int(auth.get("user_id") or 0)
        if not user_id:
            raise ValueError("使用 Access Token 时需填写用户 ID")
        out = {
            "access_token": access_token,
            "user_id": user_id,
            "default_key": str(auth.get("default_key") or "").strip(),
            "verify_ssl": auth.get("verify_ssl", True),
        }
        if auth.get("totp_secret"):
            out["totp_secret"] = auth["totp_secret"]
        if auth.get("otp_code"):
            out["otp_code"] = auth["otp_code"]
        return out
    return {
        "username": str(auth.get("username") or "").strip(),
        "password": auth.get("password") or "",
        "otp_code": str(auth.get("otp_code") or "").strip(),
        "totp_secret": str(auth.get("totp_secret") or "").strip(),
        "default_key": str(auth.get("default_key") or "").strip(),
        "verify_ssl": auth.get("verify_ssl", True),
    }


@app.get("/api/channel-types")
def channel_types():
    base_url = _parse_base_url(request.args.get("base_url", ""))
    types, source = BATCH["get_channel_types"](base_url or None)
    return jsonify({"success": True, "source": source, "data": types})


@app.post("/api/test-connection")
def test_connection():
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400

    client = BATCH["NewAPIClient"](base_url)
    try:
        auth = _parse_auth(body)
        client.set_verify_ssl(bool(auth.get("verify_ssl", True)))
        BATCH["authenticate_client"](client, auth)
        auth_mode = "access_token" if auth.get("access_token") else "password"

        status = client.get_status()
        groups = client.list_groups()
        user_groups = client.list_user_groups()
        types, source = BATCH["get_channel_types"](base_url)
        return jsonify(
            {
                "success": True,
                "message": "连接成功",
                "user_id": client.user_id,
                "role": client.role,
                "is_admin": client.is_admin(),
                "auth_mode": auth_mode,
                "normalized_base_url": base_url,
                "status": status,
                "groups": groups,
                "user_groups": user_groups,
                "type_source": source,
                "types": types,
            }
        )
    except KeyError as exc:
        return jsonify(
            {
                "success": False,
                "message": (
                    f"认证参数缺失 ({exc})，请填写 Access Token 或用户名密码"
                ),
            }
        ), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


_LOG_EXPORT_FILE_RE = re.compile(r"^usage_logs_\d{8}_\d{6}\.(xlsx|csv)$")
_LOG_EXPORT_JOB_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_LOG_EXPORT_JOBS: dict[str, dict[str, Any]] = {}
_LOG_EXPORT_JOBS_LOCK = threading.Lock()


def _latest_logs_export_path() -> Path | None:
    excel_dir = _ensure_excel_dir()
    if not excel_dir.exists():
        return None
    files = [
        path
        for path in excel_dir.iterdir()
        if path.is_file() and _LOG_EXPORT_FILE_RE.fullmatch(path.name)
    ]
    if not files:
        return None
    return max(files, key=lambda path: path.stat().st_mtime)


def _parse_logs_request(body: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """解析使用日志的公共连接和筛选参数，校验失败时抛 ValueError。"""
    base_url = _parse_base_url(body.get("base_url", ""))
    if not base_url:
        raise ValueError("请填写 New API 地址")
    filters = {
        "log_type": int(body.get("log_type") or 0),
        "start_timestamp": int(body["start_timestamp"]) if body.get("start_timestamp") else None,
        "end_timestamp": int(body["end_timestamp"]) if body.get("end_timestamp") else None,
        "username": str(body.get("username") or "").strip(),
        "token_name": str(body.get("token_name") or "").strip(),
        "model_name": str(body.get("model_name") or "").strip(),
        "group": str(body.get("group") or "").strip(),
    }
    channel_raw = body.get("channel")
    if channel_raw not in (None, ""):
        try:
            channel_id = int(channel_raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("渠道 ID 必须是数字") from exc
        if channel_id <= 0:
            raise ValueError("渠道 ID 必须大于 0")
        filters["channel"] = channel_id
    else:
        filters["channel"] = None
    auth = _parse_auth(body)
    return base_url, filters, auth


def _parse_logs_export_request(body: dict[str, Any]) -> tuple[str, str, dict[str, Any], dict[str, Any]]:
    """解析使用日志导出请求，校验失败时抛 ValueError。"""
    base_url, filters, auth = _parse_logs_request(body)
    export_format = str(body.get("format") or "xlsx").strip().lower()
    if export_format not in {"csv", "xlsx"}:
        raise ValueError("format 仅支持 csv 或 xlsx")
    return base_url, export_format, filters, auth


@app.post("/api/logs/list")
def logs_list():
    """按页查询使用日志，供页面直接展示；每页最多返回 100 条。"""
    body = request.get_json(silent=True) or {}
    try:
        base_url, filters, auth = _parse_logs_request(body)
        page = int(body.get("page") if body.get("page") not in (None, "") else 1)
        if page <= 0:
            raise ValueError("页码必须大于 0")
    except (TypeError, ValueError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400

    try:
        batch = _ensure_batch()
        client = batch["NewAPIClient"](base_url)
        batch["authenticate_client"](client, auth)
        is_admin = client.is_admin()
        result = client.list_logs(
            page=page,
            page_size=100,
            admin=is_admin,
            **filters,
        )
        items = result.get("items") or []
        return jsonify(
            {
                "success": True,
                "items": items,
                "total": result.get("total"),
                "page": result.get("page") or page,
                "page_size": min(max(int(result.get("page_size") or 100), 1), 100),
                "is_admin": is_admin,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


def _log_export_job_public(job: dict[str, Any]) -> dict[str, Any]:
    return {
        "success": True,
        "job_id": job["id"],
        "state": job["state"],
        "fetched": int(job.get("fetched") or 0),
        "total": int(job.get("total") or 0),
        "message": job.get("message") or "",
        "filename": job.get("filename") or "",
        "download": "",
        "is_admin": job.get("is_admin"),
        "gateway_total": int(job.get("gateway_total") or 0),
        "model_query": job.get("model_query") or "",
        "error": job.get("error") or "",
    }


def _update_log_export_job(job_id: str, **fields: Any) -> None:
    with _LOG_EXPORT_JOBS_LOCK:
        job = _LOG_EXPORT_JOBS.get(job_id)
        if not job:
            return
        job.update(fields)
        job["updated_at"] = time.time()


def _purge_log_export_jobs() -> None:
    cutoff = time.time() - 3600
    with _LOG_EXPORT_JOBS_LOCK:
        stale = [key for key, job in _LOG_EXPORT_JOBS.items() if float(job.get("updated_at") or 0) < cutoff]
        for key in stale:
            _LOG_EXPORT_JOBS.pop(key, None)


def _get_log_export_job_for_request(job_id: str) -> dict[str, Any] | None:
    owner_user_id, include_all = _agent_owner_scope()
    job = _LOG_EXPORT_JOBS.get(job_id)
    if not job or (not include_all and job.get("owner_user_id") != owner_user_id):
        return None
    return job


@app.post("/api/logs-export")
def logs_export():
    """启动后台导出任务，立即返回 job_id；进度用 GET /api/logs-export/jobs/<id> 轮询。"""
    _ensure_batch()
    _purge_log_export_jobs()
    body = request.get_json(silent=True) or {}
    try:
        base_url, export_format, filters, auth = _parse_logs_export_request(body)
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400

    owner_user_id, _include_all = _agent_owner_scope()
    dest_dir = _ensure_user_excel_dir(owner_user_id)
    job_id = str(uuid.uuid4())
    cancel_event = threading.Event()
    job = {
        "id": job_id,
        "state": "running",
        "fetched": 0,
        "total": 0,
        "message": "正在登录 NA…",
        "filename": "",
        "download": "",
        "is_admin": None,
        "error": "",
        "owner_user_id": owner_user_id,
        "cancel": cancel_event,
        "updated_at": time.time(),
    }
    with _LOG_EXPORT_JOBS_LOCK:
        _LOG_EXPORT_JOBS[job_id] = job

    def progress(fetched: int, total: int, message: str = "") -> None:
        _update_log_export_job(
            job_id,
            fetched=int(fetched),
            total=int(total),
            message=str(message or ""),
            state="running",
        )

    def should_cancel() -> bool:
        return cancel_event.is_set()

    def worker() -> None:
        cancelled_cls = BATCH.get("LogExportCancelled")
        try:
            if should_cancel():
                raise RuntimeError("已终止导出")
            _update_log_export_job(job_id, message="正在登录 NA…")
            client = BATCH["NewAPIClient"](base_url)
            BATCH["authenticate_client"](client, auth)
            _update_log_export_job(job_id, message="登录成功，开始分页拉取…")
            result = BATCH["run_logs_export"](
                client,
                is_admin=client.is_admin(),
                filters=filters,
                export_format=export_format,
                progress=progress,
                cancel=should_cancel,
                dest_dir=dest_dir,
            )
            if should_cancel():
                raise RuntimeError("已终止导出")
            if result.total == 0:
                if result.gateway_total and result.model_query:
                    msg = (
                        f"网关该条件下有 {result.gateway_total} 条，"
                        f"但模型名「{result.model_query}」一条都没匹配。"
                        f"请清空「模型名称」再导出这 {result.gateway_total} 条，"
                        f"或改成日志里实际出现的模型名。"
                    )
                else:
                    msg = "当前筛选条件下没有使用日志"
                _update_log_export_job(
                    job_id,
                    state="error",
                    error=msg,
                    message=msg,
                    fetched=0,
                    total=int(result.gateway_total or 0),
                    gateway_total=int(result.gateway_total or 0),
                    model_query=result.model_query or "",
                )
                return
            if result.data:
                _store_excel_bytes(result.filename, result.data, user_id=owner_user_id)
            done_message = "导出完成（网关直接导出）" if result.direct_export else "导出完成"
            if result.model_query and result.gateway_total > result.total:
                done_message = (
                    f"导出完成：{result.total} 条"
                    f"（网关共 {result.gateway_total} 条，已按模型名「{result.model_query}」筛选）"
                )
            _update_log_export_job(
                job_id,
                state="done",
                fetched=int(result.total),
                total=int(result.total),
                filename=result.filename,
                is_admin=bool(result.is_admin),
                download=f"/api/logs-export/file/{result.filename}",
                message=done_message,
                gateway_total=int(result.gateway_total or result.total),
                model_query=result.model_query or "",
            )
        except Exception as exc:  # noqa: BLE001
            if should_cancel() or (cancelled_cls and isinstance(exc, cancelled_cls)) or str(exc) == "已终止导出":
                _update_log_export_job(job_id, state="cancelled", error="已终止导出", message="已终止导出")
                return
            _update_log_export_job(
                job_id,
                state="error",
                error=_user_facing_error(exc),
                message=_user_facing_error(exc),
            )

    threading.Thread(target=worker, daemon=True, name=f"logs-export-{job_id[:8]}").start()
    return jsonify(_log_export_job_public(job))


@app.get("/api/logs-export/jobs/<job_id>")
def logs_export_job(job_id: str):
    if not _LOG_EXPORT_JOB_RE.fullmatch(job_id):
        return jsonify({"success": False, "message": "非法任务 ID"}), 400
    with _LOG_EXPORT_JOBS_LOCK:
        job = _get_log_export_job_for_request(job_id)
        if not job:
            return jsonify({"success": False, "message": "导出任务不存在或已过期"}), 404
        snapshot = _log_export_job_public(job)
    return jsonify(snapshot)


@app.post("/api/logs-export/jobs/<job_id>/cancel")
def logs_export_job_cancel(job_id: str):
    if not _LOG_EXPORT_JOB_RE.fullmatch(job_id):
        return jsonify({"success": False, "message": "非法任务 ID"}), 400
    with _LOG_EXPORT_JOBS_LOCK:
        job = _get_log_export_job_for_request(job_id)
        if not job:
            return jsonify({"success": False, "message": "导出任务不存在或已过期"}), 404
        cancel_event = job.get("cancel")
        if isinstance(cancel_event, threading.Event):
            cancel_event.set()
        if job.get("state") == "running":
            job["message"] = "正在终止导出…"
            job["updated_at"] = time.time()
        snapshot = _log_export_job_public(job)
    return jsonify(snapshot)


@app.get("/api/logs-export/info")
def logs_export_info():
    path = _latest_logs_export_path()
    exists = bool(path and path.is_file())
    return jsonify(
        {
            "success": True,
            "data": {
                "filename": path.name if exists else "",
                "path": _rel_to_root(path) if exists else "",
                "exists": exists,
            },
        }
    )


@app.get("/api/logs-export/download")
def logs_export_download_latest():
    path = _latest_logs_export_path()
    if not path or not path.is_file():
        return jsonify({"success": False, "message": "尚未生成使用日志文件，请先导出"}), 404
    return _send_excel_attachment(path)


@app.get("/api/logs-export/file/<filename>")
def logs_export_file(filename: str):
    if not _LOG_EXPORT_FILE_RE.fullmatch(filename):
        return jsonify({"success": False, "message": "非法文件名"}), 400
    path = _ensure_excel_dir() / filename
    if not path.is_file():
        return jsonify({"success": False, "message": "导出文件不存在或已清理"}), 404
    return _send_excel_attachment(path)


@app.get("/api/data-summary/info")
def data_summary_info():
    _ensure_batch()
    excel_path = BATCH["latest_excel_path"](_workspace_dir())
    exists = bool(excel_path and excel_path.exists())
    summary = BATCH["summary_workbook_stats"](excel_path) if exists else None
    balance_path = BATCH["latest_balance_excel_path"](_workspace_dir())
    balance_exists = bool(balance_path and balance_path.exists())
    return jsonify(
        {
            "success": True,
            "data": {
                "filename": excel_path.name if exists else "",
                "path": _rel_to_root(excel_path) if exists else "",
                "exists": exists,
                "auto_created": False,
                "summary": summary,
                "envs": list((summary or {}).get("channels") or BATCH["ENVS"]),
                "sheets": {
                    "channels": [f"{env}-渠道管理" for env in ((summary or {}).get("channels") or BATCH["ENVS"])],
                    "tokens": [f"{env}-令牌管理" for env in ((summary or {}).get("channels") or BATCH["ENVS"])],
                    "duplicate_channels": "重复模型",
                    "duplicate_tokens": "重复模型相关令牌",
                },
                "balance": {
                    "filename": balance_path.name if balance_exists else "",
                    "path": _rel_to_root(balance_path) if balance_exists else "",
                    "exists": balance_exists,
                },
            },
        }
    )


@app.post("/api/data-summary/inspect-auth")
def data_summary_inspect_auth():
    """采集前审查各站是否需要登录两步验证（不带验证码试登录）。"""
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    sites = _batch_parse_sites(body.get("sites") or [])
    if not sites:
        return jsonify({"success": False, "message": "请至少配置一个网站（地址 + 用户名 + 密码）"}), 400

    include_keys = bool(body.get("include_keys") or body.get("include_channel_keys"))
    items = BATCH["inspect_summary_sites_auth"](sites, include_keys=include_keys)
    collectable = [it for it in items if it.get("collectable")]
    need_prompt = [it for it in collectable if it.get("needs_otp_prompt")]
    skip_prompt = len(collectable) - len(need_prompt)
    return jsonify(
        {
            "success": True,
            "message": (
                f"审查完成：无需验证码 {skip_prompt} 个，需弹窗 {len(need_prompt)} 个"
                + (f"，不可采集 {len(items) - len(collectable)} 个" if len(items) != len(collectable) else "")
            ),
            "data": {"items": items},
        }
    )


@app.post("/api/data-summary/collect")
def data_summary_collect():
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    sites = _batch_parse_sites(body.get("sites") or [])
    if not sites:
        return jsonify({"success": False, "message": "请至少配置一个网站（地址 + 用户名 + 密码）"}), 400

    include_keys = False

    staging = bool(body.get("staging"))
    output_path = None
    raw_output = str(body.get("output_path") or body.get("target_file") or "").strip()
    if raw_output:
        try:
            output_path = _resolve_user_excel_client_path(raw_output)
        except ValueError as exc:
            return jsonify({"success": False, "message": str(exc)}), 400
        if output_path.suffix.lower() != ".xlsx":
            return jsonify({"success": False, "message": "output_path 须为 .xlsx 文件"}), 400
        if not staging or not BATCH["is_staging_excel"](output_path):
            return jsonify({"success": False, "message": "采集始终实时拉取；分站续写仅支持本次采集的 .part.xlsx 暂存文件"}), 400
    excel_path = BATCH["default_excel_path"](_workspace_dir())

    try:
        stats, saved_path = BATCH["run_data_summary_collect"](
            sites=sites,
            excel_path=excel_path,
            include_keys=include_keys,
            include_key_column=True,
            output_path=output_path,
            staging=staging,
        )
        message = (
            f"采集完成：成功 {stats.sites_ok} 个站点"
            + (f"，失败 {stats.sites_failed} 个" if stats.sites_failed else "")
        )
        if include_keys:
            message += f"；密钥获取成功 {stats.keys_fetched}"
            if stats.keys_failed:
                message += f"，失败 {stats.keys_failed}"
        return jsonify(
            {
                "success": stats.sites_ok > 0,
                "message": message,
                "data": {
                    "file": _rel_to_root(saved_path),
                    "filename": saved_path.name,
                    "sites_ok": stats.sites_ok,
                    "sites_failed": stats.sites_failed,
                    "channels_added": stats.channels_added,
                    "tokens_added": stats.tokens_added,
                    "duplicate_channels": stats.duplicate_channels,
                    "duplicate_tokens": stats.duplicate_tokens,
                    "channels_skipped_duplicate": stats.channels_skipped_duplicate,
                    "tokens_skipped_duplicate": stats.tokens_skipped_duplicate,
                    "channels_skipped_by_env": stats.channels_skipped_by_env,
                    "tokens_skipped_by_env": stats.tokens_skipped_by_env,
                    "channels_in_sheet": stats.channels_in_sheet,
                    "tokens_in_sheet": stats.tokens_in_sheet,
                    "site_results": stats.site_results,
                    "errors": stats.errors,
                    "include_keys": include_keys,
                    "keys_fetched": stats.keys_fetched,
                    "keys_failed": stats.keys_failed,
                },
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": str(exc)}), 400


@app.post("/api/data-summary/finalize")
def data_summary_finalize():
    """分站采集结束后，把 .part.xlsx 发布为正式文件，之后「下载 Excel」才指向它。"""
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    raw = str(body.get("path") or body.get("file") or body.get("output_path") or "").strip()
    if not raw:
        return jsonify({"success": False, "message": "缺少待发布文件路径"}), 400
    try:
        path = _resolve_user_excel_client_path(raw)
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    try:
        published = BATCH["publish_staging_excel"](path)
    except FileNotFoundError as exc:
        return jsonify({"success": False, "message": str(exc)}), 404
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": str(exc)}), 400
    return jsonify(
        {
            "success": True,
            "message": f"已发布 {_rel_to_root(published)}，请点「下载 Excel」",
            "data": {
                "file": _rel_to_root(published),
                "filename": published.name,
            },
        }
    )


@app.post("/api/data-summary/fill-keys")
def data_summary_fill_keys():
    """补全渠道、令牌及近一月活跃，保留密钥列但不拉取密钥。"""
    _ensure_batch()
    body = request.get_json(silent=True) or {}
    sites = _batch_parse_sites(body.get("sites") or [])
    if len(sites) != 1:
        return jsonify({"success": False, "message": "继续补全缺失项请每次只选 1 个站点"}), 400
    site = sites[0]

    try:
        result, saved_path = BATCH["fill_missing_channel_keys"](
            site=site,
            root_dir=_workspace_dir(),
            include_keys=False,
        )
        return jsonify(
            {
                "success": True,
                "message": result.get("message") or "补全完成",
                "data": {
                    **result,
                    "file": _rel_to_root(saved_path),
                    "filename": saved_path.name,
                },
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": str(exc)}), 400


@app.get("/api/data-summary/download")
def data_summary_download():
    _ensure_batch()
    try:
        excel_path = _excel_query_path(
            "file",
            "id",
            fallback=BATCH["latest_excel_path"](_workspace_dir()) or BATCH["default_excel_path"](_workspace_dir()),
            expected_kind="summary",
        )
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    if not excel_path or not excel_path.exists():
        return jsonify({"success": False, "message": "Excel 文件尚未生成，请先执行采集"}), 404
    return _send_excel_attachment(excel_path)


@app.post("/api/batch-create")
def batch_create():
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    batch_text = str(body.get("batch_text", "")).strip()

    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400
    if not batch_text:
        return jsonify({"success": False, "message": "请填写批量数据"}), 400

    auth = _parse_auth(body)
    default_key = str(body.get("default_key") or auth.get("default_key") or "").strip()

    try:
        result = BATCH["run_batch_create"](
            base_url=base_url,
            batch_text=batch_text,
            default_key=default_key,
            auth=auth,
        )
        return jsonify(
            {
                "success": result.failed_count == 0,
                "message": (
                    f"完成：成功 {result.success_count}，跳过 {result.skipped_count}，"
                    f"失败 {result.failed_count}"
                ),
                "data": {
                    "total": result.total,
                    "success_count": result.success_count,
                    "skipped_count": result.skipped_count,
                    "failed_count": result.failed_count,
                    "items": result.items,
                },
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/channel-test")
def api_channel_test():
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400
    try:
        channel_id = int(body.get("channel_id") or body.get("id") or 0)
    except (TypeError, ValueError):
        channel_id = 0
    if channel_id <= 0:
        return jsonify({"success": False, "message": "缺少渠道 ID，请先完成创建后再测试"}), 400
    models = body.get("models")
    if models is None:
        models = body.get("model") or ""
    try:
        result = BATCH["run_channel_test"](
            base_url=base_url,
            auth=_parse_auth(body),
            channel_id=channel_id,
            models=models,
            name=str(body.get("name") or "").strip(),
        )
        return jsonify(
            {
                "success": bool(result.get("success")),
                "message": result.get("message") or "",
                "data": result,
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/batch-update-channels")
def batch_update_channels():
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    batch_text = str(body.get("batch_text", "")).strip()
    dry_run = bool(body.get("dry_run", True))
    # 实际写入必须由前端显式确认；预更新的差异展示由业务层统一处理。
    overwrite_remark = body.get("overwrite_remark") is True

    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400
    if not batch_text:
        return jsonify({"success": False, "message": "请填写批量数据"}), 400

    try:
        result = BATCH["run_channel_batch_update"](
            base_url=base_url,
            batch_text=batch_text,
            auth=_parse_auth(body),
            dry_run=dry_run,
            overwrite_remark=overwrite_remark,
        )
        if result.dry_run:
            message = (
                f"预更新完成：将更新 {result.matched_count} 条，"
                f"跳过 {result.skipped_count}，失败 {result.failed_count}。"
                "请确认清单后点击「确认更新」"
            )
        else:
            message = (
                f"更新完成：已更新 {result.updated_count} 条，"
                f"跳过 {result.skipped_count}，失败 {result.failed_count}"
            )
        return jsonify(
            {
                "success": result.failed_count == 0,
                "message": message,
                "data": {
                    "total": result.total,
                    "matched_count": result.matched_count,
                    "updated_count": result.updated_count,
                    "skipped_count": result.skipped_count,
                    "failed_count": result.failed_count,
                    "remark_overwrite_candidates": result.remark_overwrite_candidates,
                    "dry_run": result.dry_run,
                    "items": result.items,
                },
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/channel-remark-sync")
def channel_remark_sync():
    """将所有渠道的 base_url 追加到 New API 的管理员备注。"""
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    dry_run = bool(body.get("dry_run", True))
    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400

    try:
        result = BATCH["run_channel_remark_sync"](
            base_url=base_url,
            auth=_parse_auth(body),
            dry_run=dry_run,
        )
        if dry_run:
            message = (
                f"备注同步预览完成：将同步 {result.matched_count} 条，"
                f"跳过 {result.skipped_count}，未完成 {result.failed_count} 条。"
            )
            if result.matched_count:
                message += "请核对清单后点击「确认同步备注」"
        else:
            message = (
                f"备注同步完成：已同步 {result.updated_count} 条，"
                f"跳过 {result.skipped_count}，未完成 {result.failed_count} 条。"
            )
        if result.failed_count:
            message += "失败项已列出渠道名称和原因。"
        return jsonify(
            {
                "success": result.failed_count == 0,
                "message": message,
                "data": {
                    "total": result.total,
                    "matched_count": result.matched_count,
                    "updated_count": result.updated_count,
                    "skipped_count": result.skipped_count,
                    "failed_count": result.failed_count,
                    "dry_run": result.dry_run,
                    "items": result.items,
                },
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/channel-models")
def channel_models():
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400

    try:
        data = BATCH["fetch_channel_models"](base_url=base_url, auth=_parse_auth(body))
        return jsonify({"success": True, "data": data})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": str(exc)}), 400


@app.post("/api/token-batch-create")
def token_batch_create():
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    batch_text = str(body.get("batch_text", "")).strip()

    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400
    if not batch_text:
        return jsonify({"success": False, "message": "请填写批量数据"}), 400

    try:
        result = BATCH["run_token_batch_create"](
            base_url=base_url,
            batch_text=batch_text,
            auth=_parse_auth(body),
        )
        return jsonify(
            {
                "success": result.failed_count == 0,
                "message": (
                    f"完成：成功 {result.success_count}，跳过 {result.skipped_count}，"
                    f"失败 {result.failed_count}"
                ),
                "data": {
                    "total": result.total,
                    "success_count": result.success_count,
                    "skipped_count": result.skipped_count,
                    "failed_count": result.failed_count,
                    "items": result.items,
                },
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/token-batch-update")
def token_batch_update():
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    batch_text = str(body.get("batch_text", "")).strip()
    dry_run = bool(body.get("dry_run", True))

    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400
    if not batch_text:
        return jsonify({"success": False, "message": "请填写批量数据"}), 400

    try:
        result = BATCH["run_token_batch_quota_update"](
            base_url=base_url,
            batch_text=batch_text,
            auth=_parse_auth(body),
            dry_run=dry_run,
        )
        if result.dry_run:
            message = (
                f"预更新完成：将更新 {result.matched_count} 条，"
                f"跳过 {result.skipped_count}，失败 {result.failed_count}。"
                "请确认清单后点击「确认更新」"
            )
        else:
            message = (
                f"更新完成：已更新 {result.updated_count} 条，"
                f"跳过 {result.skipped_count}，失败 {result.failed_count}"
            )
        return jsonify(
            {
                "success": result.failed_count == 0,
                "message": message,
                "data": {
                    "total": result.total,
                    "matched_count": result.matched_count,
                    "updated_count": result.updated_count,
                    "skipped_count": result.skipped_count,
                    "failed_count": result.failed_count,
                    "dry_run": result.dry_run,
                    "items": result.items,
                },
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": _user_facing_error(exc)}), 400


@app.post("/api/token-export")
def token_export():
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400

    pasted_keys = str(body.get("pasted_keys") or "").strip()
    try:
        result = BATCH["export_all_tokens_text"](
            base_url=base_url,
            auth=_parse_auth(body),
            pasted_keys=pasted_keys,
        )
        message = f"已导出 {result.total} 条令牌，明文秘钥 {result.key_resolved} 条"
        if result.key_missing:
            message += f"，{result.key_missing} 条未获取"
            if result.key_api_fetched == 0 and not pasted_keys:
                message += "。列表 API 已脱敏，请确认站点支持 /api/token/batch/keys，或在「从网页粘贴密钥」框粘贴名称+密钥"
            elif not pasted_keys and result.key_api_fetched > 0:
                pass
            elif not pasted_keys:
                message += "。部分秘钥未能通过 key API 获取，可尝试网页「复制密钥」后粘贴"
            elif result.pasted_matched == 0:
                message += "。粘贴内容未匹配到任何 sk- 密钥，请检查格式"
        if result.api_masked and not pasted_keys:
            message += f"（API 样例: {result.sample_api_key or '空'}...）"
        if result.key_sources:
            message += f"（来源: {'、'.join(result.key_sources)}）"
        return jsonify(
            {
                "success": True,
                "message": message,
                "data": {
                    "text": result.text,
                    "total": result.total,
                    "key_resolved": result.key_resolved,
                    "key_missing": result.key_missing,
                    "key_sources": result.key_sources,
                    "api_masked": result.api_masked,
                    "key_api_fetched": result.key_api_fetched,
                    "pasted_matched": result.pasted_matched,
                    "sample_api_key": result.sample_api_key,
                },
            }
        )
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": str(exc)}), 400


@app.post("/api/groups-list")
def groups_list():
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400

    try:
        groups = BATCH["list_site_groups"](base_url=base_url, auth=_parse_auth(body))
        return jsonify({"success": True, "data": {"groups": groups, "count": len(groups)}})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": str(exc)}), 400


@app.post("/api/groups-members")
def groups_members():
    """列出某分组下的渠道与令牌（供勾选切换）。"""
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    source_group = str(body.get("source_group") or body.get("group") or "").strip()
    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400
    if not source_group:
        return jsonify({"success": False, "message": "请选择源分组"}), 400
    try:
        data = BATCH["list_group_members"](
            base_url=base_url,
            auth=_parse_auth(body),
            source_group=source_group,
        )
        return jsonify(
            {
                "success": True,
                "message": (
                    f"分组「{source_group}」：渠道 {data.get('channel_count') or 0} 条，"
                    f"令牌 {data.get('token_count') or 0} 条"
                ),
                "data": data,
            }
        )
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": str(exc)}), 400


@app.post("/api/groups-switch")
def groups_switch():
    """将勾选的渠道或令牌从源分组切换到目标分组。"""
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    source_group = str(body.get("source_group") or "").strip()
    target_group = str(body.get("target_group") or "").strip()
    kind = str(body.get("kind") or "channel").strip()
    dry_run = bool(body.get("dry_run", False))
    ids = body.get("ids") or body.get("channel_ids") or body.get("token_ids")
    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400
    try:
        result = BATCH["run_group_switch"](
            base_url=base_url,
            auth=_parse_auth(body),
            source_group=source_group,
            target_group=target_group,
            kind=kind,
            ids=ids,
            dry_run=dry_run,
        )
        noun = "渠道" if result.kind == "channel" else "令牌"
        if result.dry_run:
            message = (
                f"预切换完成：匹配 {result.matched_count} 条{noun}，"
                f"跳过 {result.skipped_count}，失败 {result.failed_count}"
            )
        else:
            message = (
                f"切换完成：已改 {result.updated_count} 条{noun}，"
                f"跳过 {result.skipped_count}，失败 {result.failed_count}"
            )
        return jsonify(
            {
                "success": result.failed_count == 0,
                "message": message,
                "data": {
                    "total": result.total,
                    "matched_count": result.matched_count,
                    "updated_count": result.updated_count,
                    "skipped_count": result.skipped_count,
                    "failed_count": result.failed_count,
                    "dry_run": result.dry_run,
                    "kind": result.kind,
                    "source_group": result.source_group,
                    "target_group": result.target_group,
                    "items": result.items,
                    **result.extra,
                },
            }
        )
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": str(exc)}), 400


@app.post("/api/groups-create")
def groups_create():
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    groups_text = str(body.get("groups_text", "")).strip()
    default_ratio = float(body.get("default_ratio", 1))

    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400
    if not groups_text:
        return jsonify({"success": False, "message": "请填写要创建的分组名"}), 400

    try:
        result = BATCH["run_group_create"](
            base_url=base_url,
            groups_text=groups_text,
            auth=_parse_auth(body),
            default_ratio=default_ratio,
        )
        return jsonify(
            {
                "success": result.failed_count == 0,
                "message": (
                    f"完成：新建 {result.created_count}，已存在 {result.skipped_count}，"
                    f"失败 {result.failed_count}；站点共 {len(result.groups)} 个分组"
                ),
                "data": {
                    "total": result.total,
                    "created_count": result.created_count,
                    "skipped_count": result.skipped_count,
                    "failed_count": result.failed_count,
                    "groups": result.groups,
                    "items": result.items,
                },
            }
        )
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": str(exc)}), 400


def _delete_response(result, *, noun: str):
    if result.dry_run:
        message = (
            f"预删除完成：匹配 {result.matched_count} 条，"
            f"跳过 {result.skipped_count}，失败 {result.failed_count}。"
            "请确认清单后点击「确认删除」"
        )
    else:
        message = (
            f"删除完成：已删 {result.deleted_count} 条，"
            f"跳过 {result.skipped_count}，失败 {result.failed_count}"
        )
    payload = {
        "success": result.failed_count == 0,
        "message": message,
        "data": {
            "total": result.total,
            "matched_count": result.matched_count,
            "deleted_count": result.deleted_count,
            "skipped_count": result.skipped_count,
            "failed_count": result.failed_count,
            "dry_run": result.dry_run,
            "items": result.items,
            **result.extra,
        },
    }
    return jsonify(payload), 200


@app.post("/api/batch-delete-channels")
def batch_delete_channels():
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    batch_text = str(body.get("batch_text", "")).strip()
    dry_run = bool(body.get("dry_run", True))
    channel_ids = body.get("channel_ids") or body.get("ids")

    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400
    if not batch_text and not channel_ids:
        return jsonify({"success": False, "message": "请填写批量数据或指定渠道 ID"}), 400

    try:
        result = BATCH["run_channel_batch_delete"](
            base_url=base_url,
            batch_text=batch_text,
            auth=_parse_auth(body),
            dry_run=dry_run,
            channel_ids=channel_ids,
        )
        return _delete_response(result, noun="渠道")
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": str(exc)}), 400


def _status_response(result):
    action_label = "启用" if result.action == "enable" else "禁用"
    mode = getattr(result, "match_mode", "") or result.extra.get("match_mode", "")
    mode_hint = {
        "upstream": "按上游模型",
        "type": "按渠道类型全部",
        "ids": "按勾选/指定 ID",
        "name": "按名称精确匹配（渠道支持模型名）",
    }.get(mode, "")
    prefix = f"[{mode_hint}] " if mode_hint else ""
    if result.dry_run:
        message = (
            f"{prefix}预{action_label}完成：匹配 {result.matched_count} 条，"
            f"跳过 {result.skipped_count}，失败 {result.failed_count}。"
            f"请确认清单后执行确认操作"
        )
    else:
        message = (
            f"{prefix}{action_label}完成：已更新 {result.updated_count} 条，"
            f"跳过 {result.skipped_count}，失败 {result.failed_count}"
        )
    payload = {
        "success": result.failed_count == 0,
        "message": message,
        "data": {
            "total": result.total,
            "matched_count": result.matched_count,
            "updated_count": result.updated_count,
            "skipped_count": result.skipped_count,
            "failed_count": result.failed_count,
            "dry_run": result.dry_run,
            "items": result.items,
            **result.extra,
        },
    }
    return jsonify(payload), 200


@app.post("/api/batch-channel-status")
def batch_channel_status():
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    model_text = str(body.get("model_text") or body.get("models_text") or "").strip()
    models = body.get("models")
    if isinstance(models, str):
        model_text = model_text or models
        models = None
    elif not isinstance(models, list):
        models = None
    channel_type = str(body.get("channel_type") or "").strip()
    action = str(body.get("action") or "").strip()
    dry_run = bool(body.get("dry_run", True))
    match_mode = str(body.get("match_mode") or "upstream").strip() or "upstream"
    channel_ids = body.get("channel_ids") or body.get("ids")
    batch_text = str(body.get("batch_text") or "").strip()
    name_mode = match_mode in {"name", "names", "name_group", "batch"}

    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400
    if name_mode:
        if not batch_text:
            return jsonify({"success": False, "message": "请填写批量数据（名称 分组）"}), 400
    elif match_mode in {"upstream", "model", "models"} and not model_text and not models:
        return jsonify({"success": False, "message": "请填写上游模型列表"}), 400
    if not name_mode and match_mode in {"type", "all", "type_all"} and not channel_type:
        return jsonify({"success": False, "message": "请指定渠道类型"}), 400
    if not name_mode and match_mode in {"ids", "id", "channel_ids"} and not channel_ids:
        return jsonify({"success": False, "message": "请指定渠道 ID"}), 400
    if not name_mode and match_mode not in {"ids", "id", "channel_ids"} and not channel_type:
        return jsonify({"success": False, "message": "请指定渠道类型"}), 400
    if not action:
        return jsonify({"success": False, "message": "请指定 action（enable / disable）"}), 400

    try:
        result = BATCH["run_channel_batch_status"](
            base_url=base_url,
            auth=_parse_auth(body),
            model_text=model_text,
            models=models,
            channel_type=channel_type,
            action=action,
            dry_run=dry_run,
            match_mode=match_mode,
            channel_ids=channel_ids,
            batch_text=batch_text,
        )
        return _status_response(result)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": str(exc)}), 400


def _parse_optional_float(raw: Any) -> float | None:
    if raw in (None, ""):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"数值无效: {raw}") from exc


def _parse_optional_timestamp(raw: Any) -> int | None:
    if raw in (None, ""):
        return None
    if isinstance(raw, bool):
        raise ValueError(f"时间无效: {raw}")
    if isinstance(raw, (int, float)):
        ts = int(raw)
        return ts if ts > 0 else None
    text = str(raw).strip()
    if not text:
        return None
    try:
        ts = int(float(text))
        return ts if ts > 0 else None
    except (TypeError, ValueError) as exc:
        raise ValueError(f"时间无效: {raw}") from exc


@app.post("/api/channel-balance-query")
def channel_balance_query():
    """查询渠道已用额度 / 剩余余额。

    - 传 ``sites``：多站点（数据汇总 Tab）
    - 传 ``base_url``：单站点（兼容）
    """
    body = request.get_json(silent=True) or {}
    query_used = bool(body.get("query_used", True))
    query_remain = bool(body.get("query_remain", True))
    if not query_used and not query_remain:
        return jsonify({"success": False, "message": "请至少勾选「已用」或「剩余」之一"}), 400

    status_raw = body.get("status")
    status_filter: int | None = None
    if status_raw not in (None, ""):
        try:
            status_filter = int(status_raw)
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "状态筛选无效"}), 400

    try:
        used_min = _parse_optional_float(body.get("used_min"))
        used_max = _parse_optional_float(body.get("used_max"))
        remain_min = _parse_optional_float(body.get("remain_min"))
        remain_max = _parse_optional_float(body.get("remain_max"))
        start_timestamp = _parse_optional_timestamp(
            body.get("start_timestamp", body.get("start_ts"))
        )
        end_timestamp = _parse_optional_timestamp(
            body.get("end_timestamp", body.get("end_ts"))
        )
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400

    common = dict(
        query_used=query_used,
        query_remain=query_remain,
        channel_type=str(body.get("channel_type") or "").strip(),
        group=str(body.get("group") or "").strip(),
        keyword=str(body.get("keyword") or "").strip(),
        status=status_filter,
        used_preset=str(body.get("used_preset") or "all").strip() or "all",
        remain_preset=str(body.get("remain_preset") or "all").strip() or "all",
        used_min=used_min,
        used_max=used_max,
        remain_min=remain_min,
        remain_max=remain_max,
        time_preset=str(body.get("time_preset") or "all").strip() or "all",
        start_timestamp=start_timestamp,
        end_timestamp=end_timestamp,
        sort_by=str(body.get("sort_by") or "used_usd").strip() or "used_usd",
        sort_desc=bool(body.get("sort_desc", True)),
        include_activity=bool(
            BATCH["load_policy"](NEW_DIR).get("na_channel_activity_enabled")
        ),
    )

    raw_sites = body.get("sites")
    try:
        if isinstance(raw_sites, list) and raw_sites:
            _ensure_batch()
            sites = _batch_parse_sites(raw_sites)
            if not sites:
                return jsonify({"success": False, "message": "请至少填写一个有效站点地址"}), 400
            result = BATCH["run_multi_site_channel_balance_query"](
                sites=sites,
                user_id=_current_user_id(),
                **common,
            )
            metrics = []
            if result.query_used:
                metrics.append("已用")
            if result.query_remain:
                metrics.append("剩余")
            message = (
                f"多站点渠道余额查询完成（{'+'.join(metrics)}）："
                f"成功 {result.sites_ok} 站，失败 {result.sites_failed} 站，命中 {result.matched_count} 条"
            )
            return jsonify(
                {
                    "success": result.sites_ok > 0,
                    "message": message,
                    "data": {
                        "multi_site": True,
                        "sites_ok": result.sites_ok,
                        "sites_failed": result.sites_failed,
                        "matched_count": result.matched_count,
                        "count": result.matched_count,
                        "query_used": result.query_used,
                        "query_remain": result.query_remain,
                        "items": result.items,
                        "by_env": {k: len(v) for k, v in result.by_env.items()},
                        "site_results": result.site_results,
                        "errors": result.errors,
                        "presets": result.presets,
                        "sheet_names": result.sheet_names,
                        "time_range": result.time_range,
                    },
                }
            ), 200

        base_url = _parse_base_url(body.get("base_url", ""))
        if not base_url:
            return jsonify({"success": False, "message": "请填写 New API 地址或配置站点列表"}), 400
        result = BATCH["run_channel_balance_query"](
            base_url=base_url,
            auth=_parse_auth(body),
            **common,
        )
        metrics = []
        if result.query_used:
            metrics.append("已用")
        if result.query_remain:
            metrics.append("剩余")
        message = (
            f"渠道余额查询完成（{'+'.join(metrics)}）："
            f"站点共 {result.total} 条，命中 {result.matched_count} 条"
        )
        return jsonify(
            {
                "success": True,
                "message": message,
                "data": {
                    "multi_site": False,
                    "total": result.total,
                    "matched_count": result.matched_count,
                    "count": result.matched_count,
                    "query_used": result.query_used,
                    "query_remain": result.query_remain,
                    "quota_per_unit": result.quota_per_unit,
                    "channel_type": result.channel_type,
                    "type_id": result.type_id,
                    "used_preset": result.used_preset,
                    "remain_preset": result.remain_preset,
                    "items": result.items,
                    "presets": result.presets,
                    **result.extra,
                },
            }
        ), 200
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": str(exc)}), 400


@app.post("/api/channel-balance-export")
def channel_balance_export():
    """导出渠道余额 Excel；多环境时分表名为 test/uat/prod-渠道余额。"""
    body = request.get_json(silent=True) or {}
    include_used = bool(body.get("query_used", body.get("include_used", True)))
    include_remain = bool(body.get("query_remain", body.get("include_remain", True)))
    by_env = bool(body.get("by_env", True))
    raw_items = body.get("items")
    items: list = []
    if isinstance(raw_items, list) and raw_items:
        items = [item for item in raw_items if isinstance(item, dict)]
    else:
        return jsonify({"success": False, "message": "请先查询并传入要导出的渠道列表"}), 400

    if not items:
        return jsonify({"success": False, "message": "没有可导出的渠道数据"}), 400

    try:
        data, filename = BATCH["export_channel_balance_xlsx"](
            items,
            include_used=include_used,
            include_remain=include_remain,
            include_activity=bool(
                BATCH["load_policy"](NEW_DIR).get("na_channel_activity_enabled")
            ),
            by_env=by_env,
        )
        path = _store_excel_bytes(filename, data)
        return jsonify(
            {
                "success": True,
                "message": f"已写入 {_rel_to_root(path)}，请点「下载 Excel」",
                "data": {
                    "file": _rel_to_root(path),
                    "filename": path.name,
                    "count": len(items),
                },
            }
        )
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": str(exc)}), 400


@app.get("/api/channel-balance/download")
def channel_balance_download():
    """下载所选或最新一份渠道余额 Excel。"""
    _ensure_batch()
    try:
        excel_path = _excel_query_path("file", "id", fallback=BATCH["latest_balance_excel_path"](_workspace_dir()), expected_kind="balance")
    except (ValueError, FileNotFoundError) as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    if not excel_path or not excel_path.exists():
        return jsonify({"success": False, "message": "尚未生成渠道余额 Excel，请先导出"}), 404
    return _send_excel_attachment(excel_path)


@app.post("/api/token-batch-delete")
def token_batch_delete():
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    batch_text = str(body.get("batch_text", "")).strip()
    dry_run = bool(body.get("dry_run", True))

    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400
    if not batch_text:
        return jsonify({"success": False, "message": "请填写批量数据"}), 400

    try:
        result = BATCH["run_token_batch_delete"](
            base_url=base_url,
            batch_text=batch_text,
            auth=_parse_auth(body),
            dry_run=dry_run,
        )
        return _delete_response(result, noun="令牌")
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": str(exc)}), 400


@app.post("/api/token-batch-status")
def token_batch_status():
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    batch_text = str(body.get("batch_text", "")).strip()
    action = str(body.get("action") or "").strip()
    dry_run = bool(body.get("dry_run", True))

    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400
    if not batch_text:
        return jsonify({"success": False, "message": "请填写批量数据"}), 400
    if not action:
        return jsonify({"success": False, "message": "请指定 action（enable / disable）"}), 400

    try:
        result = BATCH["run_token_batch_status"](
            base_url=base_url,
            batch_text=batch_text,
            auth=_parse_auth(body),
            action=action,
            dry_run=dry_run,
        )
        return _status_response(result)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": str(exc)}), 400


@app.post("/api/groups-delete")
def groups_delete():
    body = request.get_json(silent=True) or {}
    base_url = _parse_base_url(body.get("base_url", ""))
    groups_text = str(body.get("groups_text", "")).strip()
    dry_run = bool(body.get("dry_run", True))

    if not base_url:
        return jsonify({"success": False, "message": "请填写 New API 地址"}), 400
    if not groups_text:
        return jsonify({"success": False, "message": "请填写要删除的分组名"}), 400

    try:
        result = BATCH["run_group_delete"](
            base_url=base_url,
            groups_text=groups_text,
            auth=_parse_auth(body),
            dry_run=dry_run,
        )
        return _delete_response(result, noun="分组")
    except ValueError as exc:
        return jsonify({"success": False, "message": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        return jsonify({"success": False, "message": str(exc)}), 400


def _import_module_from_path(module_name: str, file_path: Path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(module_name, file_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载模块: {file_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_agent_cli(argv: list[str], *, mode_label: str = "extract") -> int:
    log_path = na_logger.init_session_log(mode=mode_label, extra=" ".join(argv[:12]))
    na_logger.info(f"CLI 智能提取启动 | mode={mode_label} | argv={argv}")
    print(f"本次运行日志: {log_path}")
    try:
        with _LIB_LOCK:
            _pin_lib_root(AGENT_DIR)
            agent_main = _import_module_from_path("agent_cli_main", AGENT_DIR / "main.py")
        code = int(agent_main.main(argv) or 0)
        if code == 0:
            na_logger.ok(f"CLI 智能提取结束 | mode={mode_label} | exit={code}")
        else:
            na_logger.fail(f"CLI 智能提取结束 | mode={mode_label} | exit={code}")
        return code
    except Exception as exc:  # noqa: BLE001
        na_logger.error(f"CLI 智能提取异常 | mode={mode_label} | {type(exc).__name__}: {exc}")
        raise
    finally:
        na_logger.shutdown_session_log("CLI 智能提取会话结束")


def _run_batch_cli(argv: list[str], *, mode_label: str = "batch") -> int:
    log_path = na_logger.init_session_log(mode=mode_label, extra=" ".join(argv[:12]))
    na_logger.info(f"CLI 批量配置启动 | mode={mode_label} | argv={argv}")
    print(f"本次运行日志: {log_path}")
    try:
        with _LIB_LOCK:
            _pin_lib_root(BATCH_DIR)
            batch_main = _import_module_from_path("batch_cli_main", BATCH_DIR / "main.py")
        code = int(batch_main.main(argv) or 0)
        if code == 0:
            na_logger.ok(f"CLI 批量配置结束 | mode={mode_label} | exit={code}")
        else:
            na_logger.fail(f"CLI 批量配置结束 | mode={mode_label} | exit={code}")
        return code
    except Exception as exc:  # noqa: BLE001
        na_logger.error(f"CLI 批量配置异常 | mode={mode_label} | {type(exc).__name__}: {exc}")
        raise
    finally:
        na_logger.shutdown_session_log("CLI 批量配置会话结束")


def _run_serve(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="启动 NA 自动配置 Web 服务")
    parser.add_argument("--host", default="0.0.0.0", help="监听地址（默认 0.0.0.0）")
    parser.add_argument("--port", type=int, default=20033, help="监听端口（默认 20033）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    args = parser.parse_args(argv)

    local_url = f"http://127.0.0.1:{args.port}/"
    bind_url = f"http://{args.host}:{args.port}/"
    log_path = na_logger.init_session_log(
        mode="serve",
        extra=f"host={args.host} port={args.port} no_browser={args.no_browser}",
    )
    atexit.register(lambda: na_logger.shutdown_session_log("Web 服务进程退出"))

    print(f"NA 自动配置工具已启动: {bind_url}")
    print(f"本机浏览器请访问: {local_url}")
    print("包含：智能提取 Agent + 渠道/令牌/分组批量配置")
    print(f"本次启动日志: {log_path}")
    na_logger.info(f"Web 服务启动 | bind={bind_url} | local={local_url}")
    na_logger.ok(f"日志目录就绪 | {na_logger.log_dir()}")

    if not args.no_browser and sys.platform != "linux":
        webbrowser.open(local_url)
        na_logger.info(f"已尝试打开浏览器: {local_url}")

    try:
        app.run(host=args.host, port=args.port, debug=False, threaded=True)
        na_logger.ok("Web 服务正常停止")
    except Exception as exc:  # noqa: BLE001
        na_logger.error(f"Web 服务异常退出 | {type(exc).__name__}: {exc}")
        raise
    return 0


def main(argv: list[str] | None = None):
    import argparse

    argv = list(sys.argv[1:] if argv is None else argv)

    root = argparse.ArgumentParser(
        description="NA 自动配置工具（智能提取 + 批量配置）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
子命令:
  serve          启动 Web 服务（默认）
  extract        智能提取渠道行（CLI）
  extract-token  智能提取令牌行（CLI，规则拼接）
  batch          批量创建：channel（默认）/ token / group
  token-batch    批量创建令牌（等价于 batch token）
  group-batch    批量创建分组（等价于 batch group）

示例:
  python app.py
  python app.py serve --port 9000 --no-browser
  python app.py extract -f examples/agent/volcano/input.txt --json
  python app.py extract --use-llm --llm-provider mimo --llm-api-key sk-xxx -f input.txt
  python app.py extract-token -f draft.txt --json
  python app.py batch -c batch/config.json -f examples/batch/mixed/input.tsv
  python app.py batch token -c batch/config.json -f examples/batch/tokens/input.txt
  python app.py batch group -c batch/config.json -f examples/batch/groups/input.txt
  python app.py token-batch -c batch/config.json -f examples/batch/tokens/input.txt
  python app.py group-batch -c batch/config.json -f examples/batch/groups/input.txt
""",
    )
    subparsers = root.add_subparsers(dest="command")

    serve_parser = subparsers.add_parser("serve", help="启动 Web 服务")
    serve_parser.add_argument("--host", default="0.0.0.0")
    serve_parser.add_argument("--port", type=int, default=20033)
    serve_parser.add_argument("--no-browser", action="store_true")

    subparsers.add_parser("extract", help="渠道智能提取（CLI，参数见 agent/main.py -h）", add_help=False)
    subparsers.add_parser("extract-token", help="令牌智能提取（CLI）", add_help=False)
    subparsers.add_parser("batch", help="批量创建渠道/令牌/分组（CLI，见 batch/main.py -h）", add_help=False)
    subparsers.add_parser("token-batch", help="批量创建令牌（CLI）", add_help=False)
    subparsers.add_parser("group-batch", help="批量创建分组（CLI）", add_help=False)

    cli_commands = {"serve", "extract", "extract-token", "batch", "token-batch", "group-batch"}

    if argv == ["-h"] or argv == ["--help"]:
        root.print_help()
        return 0

    if not argv:
        return _run_serve([])

    legacy_serve = argv[0].startswith("-") or argv[0] not in cli_commands
    if legacy_serve:
        return _run_serve(argv)

    args, remaining = root.parse_known_args(argv)
    if args.command == "serve":
        return _run_serve(remaining)
    if args.command == "extract":
        if remaining[:1] == ["-h"] or remaining[:1] == ["--help"]:
            return _run_agent_cli(["--help"])
        return _run_agent_cli(remaining)
    if args.command == "extract-token":
        if remaining[:1] == ["-h"] or remaining[:1] == ["--help"]:
            return _run_agent_cli(["--mode", "token", "--help"], mode_label="extract-token")
        return _run_agent_cli(["--mode", "token", *remaining], mode_label="extract-token")
    if args.command == "batch":
        if remaining[:1] == ["-h"] or remaining[:1] == ["--help"]:
            return _run_batch_cli(["--help"])
        return _run_batch_cli(remaining)
    if args.command == "token-batch":
        if remaining[:1] == ["-h"] or remaining[:1] == ["--help"]:
            return _run_batch_cli(["token", "--help"], mode_label="token-batch")
        return _run_batch_cli(["token", *remaining], mode_label="token-batch")
    if args.command == "group-batch":
        if remaining[:1] == ["-h"] or remaining[:1] == ["--help"]:
            return _run_batch_cli(["group", "--help"], mode_label="group-batch")
        return _run_batch_cli(["group", *remaining], mode_label="group-batch")

    return _run_serve([])


if __name__ == "__main__":
    raise SystemExit(main())
