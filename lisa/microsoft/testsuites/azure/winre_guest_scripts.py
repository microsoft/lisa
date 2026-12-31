# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import base64
import json
import re
from datetime import datetime, timezone
from typing import Tuple

from lisa.util import SkippedException

# The active recovery handler varies by rollout, so stage remediations for both.
_CUSTOM_REMEDIATION_PATHS = (
    "C:\\Packages\\Plugins\\Microsoft.CPlat.Core."
    "WindowsRecoveryExtension\\CustomRemediations",
    "C:\\Packages\\Plugins\\Microsoft.Azure.Extensions.Edp."
    "WindowsRecoveryExtensionTest\\CustomRemediations",
)
_PREPARATION_RECEIPT_PREFIX = "WINRE_PREPARATION:"
_WINRE_CONFIGURATION_RECEIPT_PREFIX = "WINRE_CONFIGURATION:"


def test_signing_script(operation_id: str, enable_test_signing: bool) -> str:
    enable = ""
    if enable_test_signing:
        enable = r"""
$output = & bcdedit.exe /set testsigning on 2>&1
$exitCode = $LASTEXITCODE
$output | Write-Output
if ($exitCode -ne 0) {
    throw (
        "Enabling testsigning failed (exit $exitCode). " +
        "Check Secure Boot policy. $output"
    )
}
"""
    return (
        "$ErrorActionPreference = 'Stop'\n"
        "$os = Get-CimInstance -ClassName Win32_OperatingSystem\n"
        f"$operationId = '{operation_id}'\n"
        f"{enable}\n"
        "$bcd = & bcdedit.exe /enum '{current}' 2>&1\n"
        "$exitCode = $LASTEXITCODE\n"
        "$bcd | Write-Output\n"
        "if ($exitCode -ne 0) {\n"
        '    throw "Reading the current boot entry failed (exit $exitCode). $bcd"\n'
        "}\n"
        'if (($bcd -join "`n") -notmatch '
        "'(?im)^\\s*testsigning\\s+Yes\\s*$') {\n"
        '    throw "Testsigning is not enabled in the current boot entry. $bcd"\n'
        "}\n"
        "$receipt = @{\n"
        "    operationId = $operationId\n"
        "    bootTime = $os.LastBootUpTime.ToUniversalTime().ToString("
        "\"yyyy-MM-dd'T'HH:mm:ss.ffffffzzz\")\n"
        "    testSigningEnabled = $true\n"
        "}\n"
        f"Write-Output ('{_PREPARATION_RECEIPT_PREFIX}' + "
        "($receipt | ConvertTo-Json -Compress))"
    )


def parse_preparation_receipt(output: str, operation_id: str) -> datetime:
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line.startswith(_PREPARATION_RECEIPT_PREFIX):
            continue
        try:
            receipt = json.loads(line[len(_PREPARATION_RECEIPT_PREFIX) :])
        except json.JSONDecodeError as error:
            raise SkippedException(
                "Inconclusive: BugChecker preparation returned invalid JSON."
            ) from error
        if (
            receipt.get("operationId") != operation_id
            or receipt.get("testSigningEnabled") is not True
        ):
            raise SkippedException(
                "Inconclusive: BugChecker preparation did not verify test-signing."
            )
        try:
            boot_time = datetime.fromisoformat(str(receipt["bootTime"]))
        except (KeyError, ValueError) as error:
            raise SkippedException(
                "Inconclusive: BugChecker preparation returned an invalid boot time."
            ) from error
        if boot_time.tzinfo is None:
            raise SkippedException(
                "Inconclusive: BugChecker preparation boot time has no timezone."
            )
        return boot_time.astimezone(timezone.utc)
    raise SkippedException(
        "Inconclusive: BugChecker preparation did not return a verification receipt."
    )


def winre_configuration_script(operation_id: str) -> str:
    return (
        "$ErrorActionPreference = 'Stop'\n"
        f"$operationId = '{operation_id}'\n"
        "$output = & reagentc.exe /info 2>&1\n"
        "$exitCode = $LASTEXITCODE\n"
        "$output | ForEach-Object { Write-Output $_ }\n"
        "if ($exitCode -ne 0) {\n"
        '    throw "reagentc /info failed (exit $exitCode). $output"\n'
        "}\n"
        '$text = $output -join "`n"\n'
        "$statusMatch = [regex]::Match($text, "
        "'(?im)^\\s*Windows RE status:\\s*(.+?)\\s*$')\n"
        "$locationMatch = [regex]::Match($text, "
        "'(?im)^\\s*Windows RE location:\\s*(.+?)\\s*$')\n"
        "if (-not $statusMatch.Success -or "
        "$statusMatch.Groups[1].Value.Trim() -notin @('Enabled', 'Disabled')) {\n"
        "    throw 'Unsupported reagentc status output. "
        "Inspect the guest output and Windows display language.'\n"
        "}\n"
        "$status = if ($statusMatch.Success) { "
        "$statusMatch.Groups[1].Value.Trim() } else { '' }\n"
        "$location = if ($locationMatch.Success) { "
        "$locationMatch.Groups[1].Value.Trim() } else { '' }\n"
        "$wimPath = if ($location) { "
        "$location.TrimEnd('\\') + '\\Winre.wim' } else { '' }\n"
        "$wimExists = if ($wimPath) { "
        "Test-Path -LiteralPath $wimPath -PathType Leaf } else { $false }\n"
        "$receipt = @{\n"
        "    operationId = $operationId\n"
        "    status = $status\n"
        "    location = $location\n"
        "    wimExists = $wimExists\n"
        "}\n"
        f"Write-Output ('{_WINRE_CONFIGURATION_RECEIPT_PREFIX}' + "
        "($receipt | ConvertTo-Json -Compress))"
    )


def parse_winre_configuration_receipt(
    output: str,
    operation_id: str,
) -> Tuple[str, str, bool]:
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line.startswith(_WINRE_CONFIGURATION_RECEIPT_PREFIX):
            continue
        try:
            receipt = json.loads(line[len(_WINRE_CONFIGURATION_RECEIPT_PREFIX) :])
        except json.JSONDecodeError as error:
            raise SkippedException(
                "Inconclusive: reagentc returned invalid configuration JSON."
            ) from error
        if receipt.get("operationId") != operation_id:
            raise SkippedException(
                "Inconclusive: reagentc returned a mismatched operation receipt."
            )
        status = str(receipt.get("status") or "").strip()
        if status.casefold() not in ("enabled", "disabled"):
            raise SkippedException(
                "Inconclusive: reagentc returned unsupported or localized "
                "status output."
            )
        return (
            status,
            str(receipt.get("location") or "").strip(),
            receipt.get("wimExists") is True,
        )
    raise SkippedException(
        "Inconclusive: reagentc did not return a configuration receipt."
    )


def is_winre_location(location: str) -> bool:
    return bool(
        re.fullmatch(
            r"\\\\\?\\GLOBALROOT\\device\\harddisk\d+\\partition\d+\\.+",
            location,
            re.IGNORECASE,
        )
    )


def remediation_script(
    url: str,
    file_name: str,
    managed_identity_client_id: str,
) -> str:
    encoded_url = base64.b64encode(url.encode("utf-8")).decode("ascii")
    encoded_client_id = base64.b64encode(
        managed_identity_client_id.encode("utf-8")
    ).decode("ascii")
    directories = ", ".join(f"'{path}'" for path in _CUSTOM_REMEDIATION_PATHS)
    return (
        "$ErrorActionPreference = 'Stop'; "
        f"$uri = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String("
        f"'{encoded_url}')); "
        f"$clientId = [Text.Encoding]::UTF8.GetString("
        f"[Convert]::FromBase64String('{encoded_client_id}')); "
        "$resource = [uri]::EscapeDataString('https://storage.azure.com/'); "
        "$encodedClientId = [uri]::EscapeDataString($clientId); "
        "$tokenUri = 'http://169.254.169.254/metadata/identity/oauth2/token' + "
        "'?api-version=2018-02-01&resource=' + $resource + "
        "'&client_id=' + $encodedClientId; "
        "$token = (Invoke-RestMethod -UseBasicParsing -Method GET "
        "-Uri $tokenUri -Headers @{Metadata='true'} -ErrorAction Stop).access_token; "
        "$headers = @{Authorization=('Bearer ' + $token); "
        "'x-ms-version'='2023-11-03'}; "
        f"$directories = @({directories}); "
        "foreach ($directory in $directories) { "
        "if (-not (Test-Path $directory)) { "
        "New-Item -ItemType Directory -Path $directory -Force | Out-Null } }; "
        f"$destination = Join-Path $directories[0] '{file_name}'; "
        f"Invoke-WebRequest -UseBasicParsing -Uri $uri -Headers $headers "
        "-OutFile $destination -ErrorAction Stop; "
        "$directories | Select-Object -Skip 1 | ForEach-Object { "
        f"Copy-Item -LiteralPath $destination -Destination "
        f"(Join-Path $_ '{file_name}') -Force }}; "
        f"Write-Output ('Downloaded {file_name} and staged it in ' "
        "+ $directories.Count + ' remediation directories')"
    )
