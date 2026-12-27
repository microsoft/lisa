# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from pathlib import Path
from typing import Any, Dict


def runbook_data() -> Dict[str, Any]:
    defaults = {
        "asr_540_enabled": False,
        "asr_tenant_id": "",
        "asr_recovery_location": "westus2",
        "asr_operation_timeout": 7200,
        "asr_required_kernel": "default",
        **{
            f"asr_{name}": ""
            for name in (
                "primary_container_id",
                "recovery_container_id",
                "policy_id",
                "primary_cache_id",
                "recovery_cache_id",
                "recovery_network_id",
                "test_network_id",
                "recovery_subnet",
                "test_subnet",
            )
        },
    }
    return {
        "name": "ASR factory regression",
        "extension": [str(Path(__file__).parents[2] / "lisa" / "microsoft")],
        "variable": [
            {"name": name, "value": value, "is_case_visible": True}
            for name, value in defaults.items()
        ],
        "platform": [
            {
                "type": "asr_azure",
                "keep_environment": "failed",
                "asr_azure": {
                    "credential": {
                        "type": "asr_azcli",
                        "tenant_id": "$(asr_tenant_id)",
                        "allow_all_tenants": False,
                    },
                    "deploy": True,
                    "wait_delete": True,
                    "isolated_shared_resources": True,
                    "create_public_address": False,
                },
            }
        ],
        "testcase": [
            {
                "type": "asr_540",
                "criteria": {"name": "verify_asr_540", "maturity": "preview"},
                "select_action": "include",
                "enabled": "$(asr_540_enabled)",
            }
        ],
    }
