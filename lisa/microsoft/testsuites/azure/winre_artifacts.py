# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from dataclasses import dataclass
from typing import Dict

ARTIFACT_ACCOUNT_URL = "https://runtimewinreartifacts.blob.core.windows.net"
MANAGED_IDENTITY_RESOURCE_ID = (
    "/subscriptions/aedfebc9-1aa3-4ea8-b2af-dd9d7328de80/"
    "resourceGroups/Runtime-WinRE-ImageTagging-RG/providers/"
    "Microsoft.ManagedIdentity/userAssignedIdentities/winre-artifact-reader"
)
MANAGED_IDENTITY_CLIENT_ID = "8833965e-fa28-4d63-be70-776a0b762215"

BUGCHECKER_FILES = (
    "BugChecker.ps1",
    "BugChecker.cat",
    "BugChecker.inf",
    "BugChecker.sys",
)
NON_CORRECTING_REMEDIATION = "HelloWorldRemediation.exe"
CORRECTED_REMEDIATION = "CorrectedRemediation.exe"
REQUIRED_ARTIFACTS = BUGCHECKER_FILES + (
    NON_CORRECTING_REMEDIATION,
    CORRECTED_REMEDIATION,
)
ARTIFACT_PATHS = {
    "BugChecker.cat": "bugchecker/BugChecker.cat",
    "BugChecker.ps1": "bugchecker/BugChecker.ps1",
    "BugChecker.inf": "bugchecker/BugChecker.inf",
    "BugChecker.sys": "bugchecker/BugChecker.sys",
    NON_CORRECTING_REMEDIATION: (f"remediations/{NON_CORRECTING_REMEDIATION}"),
    CORRECTED_REMEDIATION: f"remediations/{CORRECTED_REMEDIATION}",
}


@dataclass(frozen=True)
class WinREArtifactConfiguration:
    account_url: str = ARTIFACT_ACCOUNT_URL
    managed_identity_resource_id: str = MANAGED_IDENTITY_RESOURCE_ID
    managed_identity_client_id: str = MANAGED_IDENTITY_CLIENT_ID

    def get_urls(self) -> Dict[str, str]:
        return {
            name: f"{self.account_url}/{path}" for name, path in ARTIFACT_PATHS.items()
        }


DEFAULT_ARTIFACT_CONFIGURATION = WinREArtifactConfiguration()
