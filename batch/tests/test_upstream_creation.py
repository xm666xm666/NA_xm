# -*- coding: utf-8 -*-
"""火山云上游创建 API 参数测试（无网络）。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lib import upstream_creation
from lib.upstream_creation import list_deployed_models, normalize_endpoint
from lib.volc_openapi import VolcOpenAPIError, VolcOpenAPIClient


class FakeClient:
    calls: list[dict] = []

    def __init__(self, access_key_id: str, secret_access_key: str, *, region: str = "cn-beijing") -> None:
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.region = region
        type(self).calls = []

    def create_project(self, **kwargs):
        self.calls.append(("create_project", kwargs))
        return {}

    def update_project(self, **kwargs):
        self.calls.append(("update_project", kwargs))
        return {}

    def delete_project(self, project_name: str):
        self.calls.append(("delete_project", {"project_name": project_name}))
        return {}

    def list_projects(self):
        self.calls.append(("list_projects", {}))
        return [
            {
                "ProjectName": "AIOps",
                "DisplayName": "AIOps-张三",
                "Description": "AI 运维",
                "ParentProjectName": "default",
                "CreateDate": "2026-10-14T14:40:00+08:00",
            }
        ]

    def list_foundation_models(self, **kwargs):
        self.calls.append(("list_foundation_models", kwargs))
        return (
            [
                {
                    "Name": "Doubao-Seedance-2.5",
                    "DisplayName": "Doubao-Seedance-2.5",
                    "PrimaryVersion": "260628",
                    "FoundationModelVersions": [
                        {"ModelVersion": "260628", "State": "Available"}
                    ],
                }
            ,
            {
                "Name": "DeepSeek-V4.1-Flash",
                "DisplayName": "DeepSeek-V4.1-Flash",
                "VendorName": "DeepSeek",
                "PrimaryVersion": "260910",
                "FoundationModelVersions": [
                    {"ModelVersion": "260910", "DisplayName": "260910", "State": "Available"},
                    {"ModelVersion": "261017", "DisplayName": "261017", "State": "Available"},
                ],
            },
            ],
            2,
        )

    def list_foundation_model_versions(self, model_name: str, **kwargs):
        self.calls.append(("list_foundation_model_versions", {"model_name": model_name, **kwargs}))
        return [{"ModelVersion": "260628", "State": "Available"}]

    def list_model_charge_items(self, **kwargs):
        self.calls.append(("list_model_charge_items", kwargs))
        return [
            {
                "FoundationModelName": "DeepSeek-V4.1-Flash",
                "DisplayName": "DeepSeek V4.1 Flash",
                "VendorName": "DeepSeek",
                "State": "Available",
                "SubServices": [{"SubService": "base", "Status": "Available"}],
            },
            {
                "FoundationModelName": "Unavailable-Model",
                "DisplayName": "Unavailable Model",
                "VendorName": "Demo",
                "State": "Unavailable",
            },
        ]

    def list_endpoints(self, project_name: str, **kwargs):
        self.calls.append(("list_endpoints", {"project_name": project_name, **kwargs}))
        return [
            {
                "Id": "ep-20261014144019-smrv7",
                "Name": "glm5.3-flash",
                "ProjectName": project_name,
                "Status": "Running",
                "ModelReference": {
                    "FoundationModel": {"Name": "GLM-5.3-Flash", "ModelVersion": "260828"}
                },
                "CreateTime": "2026-10-14T14:40:19+08:00",
            },
            {
                "Id": "ep-old-pro",
                "Name": "deepseek-old",
                "ProjectName": project_name,
                "Status": "Running",
                "ModelReference": {
                    "FoundationModel": {"Name": "deepseek-v4-pro", "ModelVersion": "260425"}
                },
                "Tags": [{"Key": "ModelVersionStatus", "Value": "即将下线"}],
                "CreateTime": "2026-10-14T14:41:19+08:00",
            },
        ]

    def get_endpoint(self, endpoint_id: str, **kwargs):
        self.calls.append(("get_endpoint", {"endpoint_id": endpoint_id, **kwargs}))
        if endpoint_id == "ep-old-pro":
            return {
                "Id": endpoint_id,
                "Status": "Running",
                "SupportRolling": True,
                "RollingId": "",
                "ModelReference": {
                    "FoundationModel": {"Name": "deepseek-v4-pro", "ModelVersion": "260425"}
                },
                "Tags": [{"Key": "ModelVersionStatus", "Value": "即将下线"}],
            }
        return {"Id": endpoint_id, "Status": "Running", "SupportRolling": False}

    def create_endpoint_rolling(self, **kwargs):
        self.calls.append(("create_endpoint_rolling", kwargs))
        return {"Id": "rolling-task-1"}

    def list_api_keys(self, project_name: str, **kwargs):
        self.calls.append(("list_api_keys", {"project_name": project_name, **kwargs}))
        return [{"Id": 12, "Name": "token-prd", "Status": "Active", "LastAccessTime": "2026-10-21T09:30:00+08:00"}]

    def create_api_key(self, **kwargs):
        self.calls.append(("create_api_key", kwargs))
        return {"Id": "apikey-new", "Name": kwargs["name"], "ApiKey": "sk-new"}

    def update_api_key(self, **kwargs):
        self.calls.append(("update_api_key", kwargs))
        return {}

    def delete_api_key(self, *, api_key_id: int | str):
        self.calls.append(("delete_api_key", {"api_key_id": api_key_id}))
        return {}

    def get_raw_api_key(self, api_key_id: int | str):
        self.calls.append(("get_raw_api_key", {"id": api_key_id}))
        return "sk-test"

    def create_endpoint(self, **kwargs):
        self.calls.append(("create_endpoint", kwargs))
        return {"Id": "ep-new"}


class FakeClientFactory:
    def __init__(self, client: FakeClient):
        self.client = client

    def __call__(self, *args, **kwargs):
        return self.client


class UpstreamCreationTests(unittest.TestCase):
    def test_build_project_display_name_uses_project_owner_rule(self):
        self.assertEqual(upstream_creation.build_project_display_name("AIOps", "张三"), "AIOps-张三")
        self.assertEqual(upstream_creation.build_project_display_name("AIOps"), "AIOps-N/A")

    def test_create_project_defaults_to_sub_project(self):
        fake = FakeClient("ak", "sk")
        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = FakeClientFactory(fake)
        try:
            result = upstream_creation.create_project(
                "ak",
                "sk",
                project_name="demo",
                owner="张三",
                description="说明",
            )
        finally:
            upstream_creation.VolcOpenAPIClient = original
        self.assertEqual(fake.calls, [
            (
                "create_project",
                {
                    "project_name": "demo",
                    "display_name": "demo-张三",
                    "description": "说明",
                    "parent_project_name": "default",
                },
            )
        ])
        self.assertEqual(result["parent_project_name"], "default")

    def test_create_project_validates_volcano_name_rules(self):
        with self.assertRaisesRegex(ValueError, "项目名称"):
            upstream_creation.create_project(
                "ak", "sk", project_name="invalid name", owner="张三"
            )

    def test_update_and_delete_project(self):
        fake = FakeClient("ak", "sk")
        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = FakeClientFactory(fake)
        try:
            updated = upstream_creation.update_project(
                "ak",
                "sk",
                project_name="demo",
                display_name="demo-李四",
                description="新备注",
            )
            deleted = upstream_creation.delete_project("ak", "sk", project_name="demo")
        finally:
            upstream_creation.VolcOpenAPIClient = original
        self.assertEqual(updated["display_name"], "demo-李四")
        self.assertEqual(deleted["project_name"], "demo")
        self.assertEqual(fake.calls, [
            ("update_project", {"project_name": "demo", "display_name": "demo-李四", "description": "新备注"}),
            ("delete_project", {"project_name": "demo"}),
        ])

    def test_normalize_project_and_search(self):
        fake = FakeClient("ak", "sk")
        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = FakeClientFactory(fake)
        try:
            rows = upstream_creation.list_projects("ak", "sk", search="张三")
        finally:
            upstream_creation.VolcOpenAPIClient = original
        self.assertEqual(rows[0]["project_name"], "AIOps")
        self.assertEqual(rows[0]["owner"], "张三")

    def test_list_projects_defaults_to_latest_first(self):
        class SortedClient:
            def __init__(self, *_args, **_kwargs):
                pass

            def list_projects(self):
                return [
                    {"ProjectName": "old", "CreateDate": "2026-01-01T00:00:00+08:00"},
                    {"ProjectName": "new", "CreateDate": "2026-10-30T00:00:00+08:00"},
                ]

        fake = SortedClient
        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = fake
        try:
            rows = upstream_creation.list_projects("ak", "sk")
        finally:
            upstream_creation.VolcOpenAPIClient = original
        self.assertEqual([row["project_name"] for row in rows], ["new", "old"])

    def test_list_projects_sorts_compact_created_dates(self):
        class SortedClient:
            def __init__(self, *_args, **_kwargs):
                pass

            def list_projects(self):
                return [
                    {"ProjectName": "old", "CreateDate": "20260101T000000Z"},
                    {"ProjectName": "new", "CreateDate": "20261030T015649Z"},
                ]

        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = SortedClient
        try:
            rows = upstream_creation.list_projects("ak", "sk")
        finally:
            upstream_creation.VolcOpenAPIClient = original
        self.assertEqual([row["project_name"] for row in rows], ["new", "old"])
        self.assertEqual(rows[0]["create_date"], "2026-10-30T01:56:49Z")

    def test_list_models_and_versions(self):
        fake = FakeClient("ak", "sk")
        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = FakeClientFactory(fake)
        try:
            models = upstream_creation.list_foundation_models("ak", "sk")
            versions = upstream_creation.list_foundation_model_versions("ak", "sk", model_name="Doubao-Seedance-2.5")
        finally:
            upstream_creation.VolcOpenAPIClient = original
        self.assertEqual(models["items"][0]["primary_version"], "260628")
        self.assertEqual(models["items"][0]["versions"][0]["model_version"], "260628")
        self.assertEqual(versions[0]["model_version"], "260628")

    def test_list_enabled_models_returns_live_catalog_and_entitlements(self):
        fake = FakeClient("ak", "sk")
        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = FakeClientFactory(fake)
        try:
            models = upstream_creation.list_enabled_models("ak", "sk")
        finally:
            upstream_creation.VolcOpenAPIClient = original
        self.assertEqual(len(models["items"]), 2)
        enabled = next(item for item in models["items"] if item["name"] == "DeepSeek-V4.1-Flash")
        self.assertEqual(enabled["display_name"], "DeepSeek-V4.1-Flash")
        self.assertEqual(enabled["primary_version"], "260910")
        self.assertEqual([item["model_version"] for item in enabled["versions"]], ["260910", "261017"])
        self.assertEqual(enabled["sub_services"], ["base:Available"])
        catalog_only = next(item for item in models["items"] if item["name"] == "Doubao-Seedance-2.5")
        self.assertEqual(catalog_only["sub_services"], [])
        self.assertFalse(any(call[0] == "list_model_charge_items" and "unavailable" in str(call).lower() for call in fake.calls))

    def test_list_enabled_models_includes_latest_models_missing_from_charge_items(self):
        class LatestModelClient:
            def __init__(self, *_args, **_kwargs):
                pass

            def list_model_charge_items(self):
                return [{
                    "FoundationModelName": "Kimi-K3.1-Pro",
                    "State": "Available",
                    "SubServices": [{"SubService": "base", "Status": "Available"}],
                }]

            def list_foundation_models(self, **_kwargs):
                return [
                    {
                        "Name": "GLM-5.4",
                        "DisplayName": "GLM-5.4",
                        "VendorName": "Z.AI",
                        "PrimaryVersion": "261123",
                        "FoundationModelVersions": [{"ModelVersion": "261123", "State": "Available"}],
                    },
                    {
                        "Name": "Kimi-K3.1-Pro",
                        "PrimaryVersion": "261024",
                        "FoundationModelVersions": [{"ModelVersion": "261024", "State": "Available"}],
                    },
                    {
                        "Name": "Hidden-Free-Model",
                        "FoundationModelTag": {"CustomizedTags": ["免费", "推理隐藏"]},
                    },
                ], 3

        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = LatestModelClient
        try:
            models = upstream_creation.list_enabled_models("ak", "sk")
        finally:
            upstream_creation.VolcOpenAPIClient = original

        self.assertEqual([item["name"] for item in models["items"]], ["GLM-5.4", "Kimi-K3.1-Pro"])
        self.assertEqual(models["items"][0]["primary_version"], "261123")
        self.assertEqual(models["total"], 2)

    def test_list_endpoints_and_create_endpoint(self):
        fake = FakeClient("ak", "sk")
        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = FakeClientFactory(fake)
        try:
            rows = upstream_creation.list_endpoints("ak", "sk", project_name="AIOps")
            created = upstream_creation.create_endpoint(
                "ak",
                "sk",
                name="demo-ep",
                project_name="AIOps",
                model_name="Doubao-Seedance-2.5",
                model_version="260628",
            )
        finally:
            upstream_creation.VolcOpenAPIClient = original
        self.assertEqual(rows[0]["id"], "ep-20261014144019-smrv7")
        self.assertEqual(rows[0]["model_service"], "GLM-5.3-Flash｜260828")
        self.assertEqual(rows[1]["tags"], ["即将下线"])
        self.assertEqual(created["endpoint_id"], "ep-new")

    def test_list_deployed_models_scopes_project_and_merges_tags(self):
        fake = FakeClient("ak", "sk")
        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = FakeClientFactory(fake)
        try:
            rows = list_deployed_models("ak", "sk", project_name="AIOps")
        finally:
            upstream_creation.VolcOpenAPIClient = original
        self.assertEqual(len(rows["items"]), 2)
        self.assertEqual(rows["project_count"], 1)
        old = next(row for row in rows["items"] if row["model_name"] == "deepseek-v4-pro")
        self.assertEqual(old["model_version"], "260425")
        self.assertEqual(old["endpoint_count"], 1)
        self.assertEqual(old["projects"], ["AIOps"])
        self.assertEqual(old["tags"], ["即将下线"])

    def test_list_endpoints_adds_lifecycle_tag_from_model_version(self):
        class LifecycleClient:
            def __init__(self, *_args, **_kwargs):
                pass

            def list_foundation_model_versions(self, model_name: str, **_kwargs):
                return [{
                    "ModelVersion": "260425",
                    "State": "Retiring",
                }]

            def list_endpoints(self, project_name: str, **_kwargs):
                return [{
                    "Id": "ep-1",
                    "Name": "old-endpoint",
                    "ProjectName": project_name,
                    "Status": "Running",
                    "ModelReference": {
                        "FoundationModel": {"Name": "deepseek-v4-pro", "ModelVersion": "260425"}
                    },
                }]

        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = LifecycleClient
        try:
            rows = upstream_creation.list_endpoints("ak", "sk", project_name="AIOps")
        finally:
            upstream_creation.VolcOpenAPIClient = original
        self.assertEqual(rows[0]["tags"], ["即将下线"])

    def test_endpoint_tags_hide_system_internal_tags(self):
        endpoint = normalize_endpoint({
            "Id": "ep-1",
            "Tags": [
                {"Key": "sys:ark:createdBy", "Value": "Root/2105861601"},
                {"Key": "createdBy", "Value": "Root/2105861601"},
                "sys:ark:createdBy:Root/2105861601",
                {"Key": "ModelVersionStatus", "Value": "即将下线"},
            ],
            "ModelReference": {"FoundationModel": {"Name": "DeepSeek-V4-Pro"}},
        })
        self.assertEqual(endpoint["tags"], ["即将下线"])

    def test_endpoint_tags_show_dash_without_business_tags(self):
        endpoint = normalize_endpoint({
            "Id": "ep-1",
            "Tags": [{"Key": "sys:ark:createdBy", "Value": "Root/2105861601"}],
        })
        self.assertEqual(endpoint["tags"], [])

    def test_create_endpoint_activates_model_service_and_retries(self):
        class ServiceNotOpenClient:
            def __init__(self, access_key_id: str, secret_access_key: str, *, region: str = "cn-beijing") -> None:
                self.access_key_id = access_key_id
                self.secret_access_key = secret_access_key
                self.region = region
                self.calls = []

            def create_endpoint(self, **kwargs):
                self.calls.append(("create_endpoint", kwargs))
                if len([call for call in self.calls if call[0] == "create_endpoint"]) == 1:
                    raise VolcOpenAPIError(
                        "CreateEndpoint 失败: service not open",
                        code="OperationDenied.ServiceNotOpen",
                    )
                return {"Id": "ep-new"}

            def activate_model_service(self, **kwargs):
                self.calls.append(("activate_model_service", kwargs))
                return {"State": "Available"}

        fake = ServiceNotOpenClient("ak", "sk")
        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = lambda *args, **kwargs: fake
        try:
            result = upstream_creation.create_endpoint(
                "ak",
                "sk",
                name="demo-ep",
                project_name="AIOps",
                model_name="DeepSeek-V4.1-Flash",
                model_version="economy",
            )
        finally:
            upstream_creation.VolcOpenAPIClient = original
        self.assertEqual(result["endpoint_id"], "ep-new")
        self.assertEqual(fake.calls, [
            ("create_endpoint", {
                "name": "demo-ep",
                "project_name": "AIOps",
                "model_name": "DeepSeek-V4.1-Flash",
                "model_version": "economy",
                "description": "",
                "rpm": None,
                "tpm": None,
            }),
            ("activate_model_service", {"model_name": "DeepSeek-V4.1-Flash", "sub_services": ["base"]}),
            ("create_endpoint", {
                "name": "demo-ep",
                "project_name": "AIOps",
                "model_name": "DeepSeek-V4.1-Flash",
                "model_version": "economy",
                "description": "",
                "rpm": None,
                "tpm": None,
            }),
        ])

    def test_list_api_keys_does_not_expose_plain_key(self):
        fake = FakeClient("ak", "sk")
        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = FakeClientFactory(fake)
        try:
            rows = upstream_creation.list_api_keys("ak", "sk", project_name="AIOps")
        finally:
            upstream_creation.VolcOpenAPIClient = original
        self.assertEqual(rows[0]["id"], "12")
        self.assertEqual(rows[0]["name"], "token-prd")
        self.assertEqual(rows[0]["status"], "Active")
        self.assertEqual(rows[0]["last_access_time"], "2026-10-21T09:30:00+08:00")
        self.assertNotIn("api_key", rows[0])
        self.assertFalse(any(call[0] == "get_raw_api_key" for call in fake.calls))

    def test_create_api_key_ip_whitelist_requires_custom_permission(self):
        fake = FakeClient("ak", "sk")
        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = FakeClientFactory(fake)
        try:
            with self.assertRaisesRegex(ValueError, "自定义"):
                upstream_creation.create_api_key(
                    "ak",
                    "sk",
                    project_name="AIOps",
                    name="api-key-demo",
                    ip_whitelist=["192.168.1.10/24"],
                    ip_whitelist_enabled=True,
                )
            row = upstream_creation.create_api_key(
                "ak",
                "sk",
                project_name="AIOps",
                name="api-key-demo",
                permission="custom",
                model_ids=["Doubao-Seedance-2.5"],
                ip_whitelist=["192.168.1.10/24"],
                ip_whitelist_enabled=True,
            )
        finally:
            upstream_creation.VolcOpenAPIClient = original
        create_call = next(call for call in fake.calls if call[0] == "create_api_key")
        self.assertEqual(create_call[1]["project_name"], "AIOps")
        self.assertEqual(create_call[1]["name"], "api-key-demo")
        self.assertEqual(create_call[1]["access_control_info"], {
            "AllowAll": False,
            "AccessRules": {
                "model": {"Effect": "allow", "EffectToAll": False, "Ids": ["Doubao-Seedance-2.5"]},
                "endpoint": {"Effect": "allow", "EffectToAll": False, "Ids": []},
            },
        })
        self.assertEqual(create_call[1]["ip_whitelist_info"], {
            "Enabled": True,
            "Contents": [{"Subnet": "192.168.1.10/24"}],
        })
        self.assertEqual(row["permission"], "custom")
        self.assertNotIn("api_key", row)

    def test_update_api_key_custom_permission_and_ip_whitelist(self):
        fake = FakeClient("ak", "sk")
        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = FakeClientFactory(fake)
        try:
            upstream_creation.update_api_key(
                "ak",
                "sk",
                api_key_id="apikey-new",
                name="restricted",
                permission="custom",
                model_ids="Doubao-Seedance-2.5,GLM-5.3-Flash",
                endpoint_ids=["ep-new"],
                ip_whitelist_enabled=True,
                ip_whitelist="192.168.1.1 192.168.1.10-192.168.1.100",
            )
        finally:
            upstream_creation.VolcOpenAPIClient = original
        update_call = next(call for call in fake.calls if call[0] == "update_api_key")
        self.assertEqual(update_call[1]["api_key_id"], "apikey-new")
        self.assertEqual(update_call[1]["access_control_info"], {
            "AllowAll": False,
            "AccessRules": {
                "model": {"Effect": "allow", "EffectToAll": False, "Ids": ["Doubao-Seedance-2.5", "GLM-5.3-Flash"]},
                "endpoint": {"Effect": "allow", "EffectToAll": False, "Ids": ["ep-new"]},
            },
        })
        self.assertEqual(update_call[1]["ip_whitelist_info"], {
            "Enabled": True,
            "Contents": [
                {"IP": "192.168.1.1"},
                {"IPRange": {"StartIP": "192.168.1.10", "EndIP": "192.168.1.100"}},
            ],
        })

    def test_set_api_key_disabled(self):
        fake = FakeClient("ak", "sk")
        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = FakeClientFactory(fake)
        try:
            result = upstream_creation.set_api_key_disabled(
                "ak",
                "sk",
                api_key_id="12",
                disabled=True,
            )
        finally:
            upstream_creation.VolcOpenAPIClient = original
        update_call = next(call for call in fake.calls if call[0] == "update_api_key")
        self.assertEqual(update_call[1]["disable"], True)
        self.assertEqual(result, {"id": "12", "disabled": True})

    def test_delete_api_key_uses_console_action_id(self):
        fake = FakeClient("ak", "sk")
        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = FakeClientFactory(fake)
        try:
            result = upstream_creation.delete_api_key("ak", "sk", api_key_id="12")
        finally:
            upstream_creation.VolcOpenAPIClient = original
        self.assertEqual(fake.calls, [("delete_api_key", {"api_key_id": "12"})])
        self.assertEqual(result, {"id": "12", "deleted": True})

    def test_volc_client_delete_api_key_action(self):
        client = VolcOpenAPIClient("ak", "sk")
        calls = []
        client.request = lambda **kwargs: calls.append(kwargs) or {}
        client.delete_api_key(api_key_id="12")
        self.assertEqual(calls[0]["action"], "DeleteApiKey")
        self.assertEqual(calls[0]["body"], {"Id": 12})

    def test_volc_client_update_api_key_disable_field(self):
        client = VolcOpenAPIClient("ak", "sk")
        calls = []
        client.request = lambda **kwargs: calls.append(kwargs) or {}
        client.update_api_key(api_key_id="12", disable=True)
        self.assertEqual(calls[0]["action"], "UpdateApiKey")
        self.assertEqual(calls[0]["body"], {"Id": 12, "Disable": True})

    def test_volc_client_endpoint_lifecycle_actions(self):
        client = VolcOpenAPIClient("ak", "sk")
        calls = []
        client.request = lambda **kwargs: calls.append(kwargs) or {}
        client.update_endpoint(endpoint_id="ep-1", name="new-name", description="desc")
        client.stop_endpoint(endpoint_id="ep-1")
        client.start_endpoint(endpoint_id="ep-1")
        client.delete_endpoint(endpoint_id="ep-1")
        self.assertEqual([call["action"] for call in calls], ["UpdateEndpoint", "StopEndpoint", "StartEndpoint", "DeleteEndpoint"])
        self.assertEqual(calls[0]["body"], {"Id": "ep-1", "Name": "new-name", "Description": "desc"})

    def test_rolling_update_scan_does_not_create_task(self):
        fake = FakeClient("ak", "sk")
        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = FakeClientFactory(fake)
        try:
            result = upstream_creation.rolling_update_all_endpoints(
                "ak",
                "sk",
                old_model_name="DeepSeek-V4-Pro",
                old_model_version="260425",
                new_model_name="deepseek-v4-pro",
                new_model_version="261101",
                dry_run=True,
            )
        finally:
            upstream_creation.VolcOpenAPIClient = original
        self.assertFalse(any(call[0] == "create_endpoint_rolling" for call in fake.calls))
        self.assertEqual(result["candidate_total"], 1)
        self.assertEqual(result["items"][0]["endpoint_id"], "ep-old-pro")
        self.assertTrue(result["items"][0]["support_rolling"])
        self.assertEqual(result["items"][0]["tags"], ["即将下线"])

    def test_rolling_update_rejects_same_model_version(self):
        fake = FakeClient("ak", "sk")
        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = FakeClientFactory(fake)
        try:
            with self.assertRaisesRegex(ValueError, "无需切换"):
                upstream_creation.rolling_update_all_endpoints(
                    "ak",
                    "sk",
                    old_model_name="DeepSeek-V4.1-Flash",
                    old_model_version="261017",
                    new_model_name="deepseek-v4.1-flash",
                    new_model_version="261017",
                    dry_run=True,
                )
        finally:
            upstream_creation.VolcOpenAPIClient = original
        self.assertFalse(any(call[0] == "list_endpoints" for call in fake.calls))

    def test_rolling_update_skips_unsupported_and_creates_task(self):
        fake = FakeClient("ak", "sk")
        original = upstream_creation.VolcOpenAPIClient
        upstream_creation.VolcOpenAPIClient = FakeClientFactory(fake)
        try:
            result = upstream_creation.rolling_update_all_endpoints(
                "ak",
                "sk",
                old_model_name="deepseek-v4-pro",
                old_model_version="260425",
                new_model_name="deepseek-v4-pro",
                new_model_version="261101",
                dry_run=False,
            )
        finally:
            upstream_creation.VolcOpenAPIClient = original
        rolling_call = next(call for call in fake.calls if call[0] == "create_endpoint_rolling")
        self.assertEqual(rolling_call[1]["endpoint_id"], "ep-old-pro")
        self.assertEqual(result["updated_total"], 1)
        self.assertEqual(result["items"][0]["rolling_id"], "rolling-task-1")


if __name__ == "__main__":
    unittest.main()
