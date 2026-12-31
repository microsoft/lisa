# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from dataclasses import dataclass
from typing import Dict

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
    account_url: str
    managed_identity_resource_id: str
    managed_identity_client_id: str

    def get_urls(self) -> Dict[str, str]:
        return {
            name: f"{self.account_url}/{path}" for name, path in ARTIFACT_PATHS.items()
        }
