# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import json
import time
from typing import Any, Dict, Optional, Tuple

from azure.core.exceptions import ResourceExistsError
from azure.mgmt.compute.models import RunCommandInput

from lisa import Node
from lisa.sut_orchestrator.azure.common import (
    get_compute_client,
    get_node_context,
    wait_operation,
)
from lisa.sut_orchestrator.azure.features import AzureExtension
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform
from lisa.util import LisaException


def wait_for_windows_guest_agent(node: Node, timeout: int = 900) -> None:
    extension = node.features[AzureExtension]
    platform = extension._platform  # type: ignore
    assert isinstance(platform, AzurePlatform)
    context = get_node_context(node)
    compute = get_compute_client(platform)
    deadline = time.monotonic() + timeout
    last_status = ""
    while True:
        view = compute.virtual_machines.instance_view(
            context.resource_group_name, context.vm_name
        )
        agent = view.vm_agent
        statuses = agent.statuses if agent and agent.statuses else []
        last_status = str(statuses[0].display_status) if statuses else ""
        if last_status.casefold() == "ready":
            return
        if time.monotonic() >= deadline:
            raise LisaException(
                f"Windows guest agent was not Ready within {timeout} seconds; "
                f"last status: {last_status!r}"
            )
        time.sleep(10)


def run_windows_powershell(
    node: Node,
    script: str,
    timeout: int = 120,
    expected_exit_code: int = 0,
) -> str:
    extension = node.features[AzureExtension]
    platform = extension._platform  # type: ignore
    assert isinstance(platform, AzurePlatform)
    context = get_node_context(node)
    timeout = max(timeout, 600)
    compute = get_compute_client(platform)
    deadline = time.monotonic() + timeout
    while True:
        try:
            operation = compute.virtual_machines.begin_run_command(
                resource_group_name=context.resource_group_name,
                vm_name=context.vm_name,
                parameters=RunCommandInput(
                    command_id="RunPowerShellScript",
                    script=[script],
                ),
            )
            break
        except ResourceExistsError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(10)
    response = wait_operation(
        operation, time_out=timeout, failure_identity="Windows guest validation"
    )
    statuses = (response or {}).get("value") or []
    output = "\n".join(str(item.get("message") or "") for item in statuses)
    failed = any(
        str(item.get("code") or "").lower().endswith("/failed")
        or str(item.get("level") or "").lower() == "error"
        for item in statuses
    )
    if (expected_exit_code == 0 and failed) or (expected_exit_code != 0 and not failed):
        raise LisaException(f"Windows guest PowerShell validation failed: {output}")
    return output.strip()


def assert_windows_file_content(node: Node, path: str, expected: str) -> None:
    path_json = json.dumps(path)
    expected_json = json.dumps(expected)
    run_windows_powershell(
        node,
        "$ErrorActionPreference = 'Stop'\n"
        f"$path = {path_json}\n"
        "if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { "
        f"throw 'Missing {path}' }}\n"
        "[string]$actual = [IO.File]::ReadAllText($path)\n"
        f'if ($actual -ne {expected_json}) {{ throw "Unexpected content: $actual" }}\n',
    )


def remove_windows_path(node: Node, path: str) -> None:
    run_windows_powershell(
        node,
        "$ErrorActionPreference = 'SilentlyContinue'\n"
        f"Remove-Item -LiteralPath {json.dumps(path)} -Recurse -Force",
    )


def extension_status(extension: AzureExtension, name: str) -> Tuple[str, str]:
    resource = extension.get(name=name)
    state = str(resource.provisioning_state or "")
    view = resource.instance_view
    statuses = view.statuses if view and view.statuses else []
    message = "\n".join(str(status.message or "") for status in statuses)
    codes = " ".join(str(status.code or "") for status in statuses)
    return state, f"{codes}\n{message}".strip()


def wait_for_extension_status(
    extension: AzureExtension,
    name: str,
    contains: Optional[str] = None,
    failure: bool = False,
    timeout: int = 300,
) -> Tuple[str, str]:
    deadline = time.monotonic() + timeout
    while True:
        state, status = extension_status(extension, name)
        terminal_failure = (
            state.lower() in ("failed", "canceled") or "failed" in status.lower()
        )
        terminal_success = state.lower() == "succeeded"
        terminal = terminal_failure if failure else terminal_success
        content_match = contains is None or contains.lower() in status.lower()
        if terminal and content_match:
            return state, status
        if time.monotonic() >= deadline:
            break
        time.sleep(2)
    expected = "failure" if failure else "success"
    detail = f"containing {contains!r}" if contains else ""
    raise LisaException(
        f"Timed out waiting for extension {name!r} {expected} {detail}: "
        f"state={state!r}, status={status!r}"
    )


def create_windows_test_user(node: Node, username: str, password: str) -> None:
    values = {"username": username, "password": password}
    payload = json.dumps(values).replace("'", "''")
    run_windows_powershell(
        node,
        "$ErrorActionPreference = 'Stop'\n"
        f"$values = ConvertFrom-Json '{payload}'\n"
        "$user = Get-LocalUser -Name $values.username "
        "-ErrorAction SilentlyContinue\n"
        "if ($null -ne $user) { Remove-LocalUser -Name $values.username }\n"
        "$secure = ConvertTo-SecureString $values.password -AsPlainText -Force\n"
        "New-LocalUser -Name $values.username "
        "-Password $secure -PasswordNeverExpires | Out-Null\n"
        "Add-LocalGroupMember -Group 'Administrators' -Member $values.username "
        "-ErrorAction SilentlyContinue\n",
    )


def remove_windows_test_user(node: Node, username: str) -> None:
    run_windows_powershell(
        node,
        "$ErrorActionPreference = 'SilentlyContinue'\n"
        f"Remove-LocalUser -Name {json.dumps(username)}\n",
    )


def extension_settings_message(result: Dict[str, Any]) -> str:
    try:
        return json.dumps(result, default=str)
    except TypeError:
        return str(result)
