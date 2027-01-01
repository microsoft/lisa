# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import hashlib
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, Set

from azure.core.exceptions import ResourceNotFoundError
from azure.core.pipeline.policies import SansIOHTTPPolicy
from dataclasses_json import dataclass_json
from msrestazure.azure_cloud import AZURE_PUBLIC_CLOUD, Cloud

from lisa import schema
from lisa.environment import Environment
from lisa.sut_orchestrator.azure import platform_ as azure_platform
from lisa.sut_orchestrator.azure.common import (
    STORAGE_CONTAINER_BLOB_PATTERN,
    get_resource_management_client,
    get_storage_client,
    wait_operation,
)
from lisa.sut_orchestrator.azure.credential import (
    AzureCliCredentialImpl,
    AzureCredentialSchema,
)
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform, AzurePlatformSchema
from lisa.util import LisaException, constants
from lisa.util.logger import Logger
from lisa.util.parallel import check_cancelled

ASR_AZURE = "asr_azure"


class AsrCliCredential(AzureCliCredentialImpl):
    @classmethod
    def type_name(cls) -> str:
        return "asr_azcli"

    def __init__(
        self,
        runbook: AzureCredentialSchema,
        logger: Logger,
        cloud: Cloud = AZURE_PUBLIC_CLOUD,
    ) -> None:
        if not runbook.tenant_id or not constants.GUID_REGEXP.fullmatch(
            runbook.tenant_id.lower()
        ):
            raise LisaException(
                "ASR requires an explicit tenant UUID in its runbook; "
                "environment and active CLI tenants are not accepted as substitutes."
            )
        if runbook.allow_all_tenants:
            raise LisaException("ASR credentials cannot allow all tenants")
        super().__init__(runbook, logger=logger, cloud=cloud)


class _IsolatedDeleteCancelled(LisaException):
    pass


class _IsolatedDeletePolicy(SansIOHTTPPolicy):  # type: ignore[misc]
    def __init__(self, guard: Callable[[Any], None]) -> None:
        self._guard = guard

    def on_request(self, request: Any) -> None:
        if request.context.options.pop("lisa_isolated_delete", False):
            request.context["lisa_isolated_delete"] = True
        if request.context.get("lisa_isolated_delete", False):
            self._guard(request)


@dataclass_json()
@dataclass
class AsrAzurePlatformSchema(AzurePlatformSchema):
    isolated_shared_resources: bool = True


class AsrAzurePlatform(AzurePlatform):
    def __init__(
        self, runbook: schema.Platform, *, approved_runner: bool = False
    ) -> None:
        super().__init__(runbook)
        self._approved_runner = approved_runner

    @classmethod
    def type_name(cls) -> str:
        return ASR_AZURE

    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        if not self._approved_runner:
            raise LisaException("ASR platform requires the ASR lifecycle runner")
        if self.runbook.keep_environment != constants.ENVIRONMENT_KEEP_FAILED:
            raise LisaException(
                "ASR requires keep_environment=failed before allocation"
            )
        azure = self.runbook.get_extended_runbook(AsrAzurePlatformSchema)
        if azure.virtual_network_resource_group:
            raise LisaException("ASR cannot attach to an existing virtual network")
        if (
            not azure.isolated_shared_resources
            or azure.resource_group_name
            or not azure.deploy
        ):
            raise LisaException(
                "ASR isolation requires deploy=true and generated "
                "source resource groups"
            )
        if (
            not azure.credential
            or azure.credential.type != AsrCliCredential.type_name()
        ):
            raise LisaException("ASR requires tenant-scoped asr_azcli credentials")
        isolation_id = uuid.uuid4().hex
        azure.shared_resource_group_name = f"lisa-isolated-{isolation_id}"
        azure.resource_group_tags = {
            **(azure.resource_group_tags or {}),
            "lisa-isolated-run": isolation_id,
        }
        self._isolated_shared_resource_group = azure.shared_resource_group_name
        self._isolated_run_id = isolation_id
        self._isolated_environment_groups: Set[str] = set()
        self._isolated_delete_failures: Dict[str, str] = {}
        self._isolated_preparation_failures: Set[str] = set()
        try:
            super()._initialize(*args, **kwargs)
        except Exception:
            self._retain_preparation_failure(azure.shared_resource_group_name)
            raise

    def _get_resource_management_client(self) -> Any:
        return get_resource_management_client(
            self.credential,
            self.subscription_id,
            self.cloud,
            per_retry_policies=[_IsolatedDeletePolicy(self._guard_isolated_delete)],
        )

    def _create_resource_group(self, name: str, location: str, log: Logger) -> None:
        self._check_isolated_group_ownership(name)
        super()._create_resource_group(name, location, log)
        if not self._check_isolated_group_ownership(name):
            raise LisaException("Created isolated resource group is absent")

    def _get_environment_resource_group_name(self, environment: Environment) -> str:
        if not self._azure_runbook.deploy or self._azure_runbook.resource_group_name:
            raise LisaException(
                "Isolation requires deployment into a generated source group"
            )
        normalized = constants.NORMALIZE_PATTERN.sub("-", constants.RUN_NAME)
        name = (
            f"{normalized[:20]}-{self._isolated_run_id}-"
            f"e{environment.id}-{uuid.uuid4().hex[:12]}"
        )
        azure_platform.get_environment_context(
            environment
        ).resource_group_is_specified = True
        self._isolated_environment_groups.add(name)
        self._check_isolated_group_ownership(name)
        return name

    def _deploy_environment(self, environment: Environment, log: Logger) -> None:
        try:
            super()._deploy_environment(environment, log)
        except Exception:
            self._retain_preparation_failure(
                azure_platform.get_environment_context(environment).resource_group_name
            )
            raise

    def _retain_preparation_failure(self, name: str) -> None:
        if name and self.runbook.keep_environment in (
            constants.ENVIRONMENT_KEEP_FAILED,
            constants.ENVIRONMENT_KEEP_ALWAYS,
        ):
            self._isolated_preparation_failures.add(name)

    def _maybe_retry_with_bumped_osdisk_size(
        self,
        error_message: str,
        location: str,
        deployment_parameters: Dict[str, Any],
        log: Logger,
        environment: Environment,
        attempt: int,
    ) -> bool:
        # Surface the required size instead of redeploying into the same group.
        return False

    def _delete_environment(self, environment: Environment, log: Logger) -> None:
        name = azure_platform.get_environment_context(environment).resource_group_name
        if name and not self._azure_runbook.dry_run:
            self._delete_isolated_source_group(name)

    def _delete_isolated_source_group(self, group_name: str) -> None:
        assert self._rm_client
        try:
            if not self._check_isolated_group_ownership(group_name):
                return
            groups = self._rm_client.resource_groups
            if not groups.check_existence(group_name):
                return
            if self._isolated_cleanup_cancelled():
                return
            wait_operation(
                groups.begin_delete(
                    group_name, lisa_isolated_delete=True, retry_total=0
                ),
                time_out=1800,
                failure_identity=f"delete isolated source group {group_name}",
            )
            if groups.check_existence(group_name):
                raise LisaException("Source group still exists after deletion")
        except _IsolatedDeleteCancelled:
            return
        except Exception as error:
            self._isolated_delete_failures[group_name] = str(error)
            raise LisaException(
                f"Isolated source resource group deletion failed: {group_name}"
            ) from error

    def _check_isolated_group_ownership(self, group_name: str) -> bool:
        assert self._rm_client
        try:
            group = self._rm_client.resource_groups.get(group_name)
        except ResourceNotFoundError:
            return False
        if (group.tags or {}).get("lisa-isolated-run") != self._isolated_run_id:
            raise LisaException("Refusing to use or delete an unowned isolated group")
        return True

    def _guard_isolated_delete(self, request: Any) -> None:
        if (
            request.http_request.method == "DELETE"
            and self._isolated_cleanup_cancelled()
        ):
            raise _IsolatedDeleteCancelled(
                "Retaining isolated group after cancellation"
            )

    def _isolated_cleanup_cancelled(self) -> bool:
        try:
            check_cancelled()
        except LisaException:
            self.runbook.keep_environment = constants.ENVIRONMENT_KEEP_ALWAYS
            return True
        return False

    def _cleanup(self) -> None:
        group_name = getattr(self, "_isolated_shared_resource_group", "")
        if not group_name:
            return
        if self._isolated_delete_failures:
            raise LisaException(
                "Isolated teardown incomplete; bootstrap retained for groups: "
                + ", ".join(sorted(self._isolated_delete_failures))
            )
        if self.runbook.keep_environment == constants.ENVIRONMENT_KEEP_ALWAYS:
            self._log.warning(
                f"Retaining isolated bootstrap group {group_name}: "
                "keep_environment=always"
            )
            return
        if self._isolated_preparation_failures:
            self._log.warning(
                f"Retaining isolated bootstrap group {group_name} after failed "
                "deployment preparation: "
                + ", ".join(sorted(self._isolated_preparation_failures))
            )
            return
        assert self._rm_client
        groups = self._rm_client.resource_groups
        for source_group in sorted(self._isolated_environment_groups):
            if groups.check_existence(source_group):
                self._log.info(
                    f"Retaining isolated bootstrap group {group_name}: "
                    f"environment group {source_group} still exists"
                )
                return
        if not self._check_isolated_group_ownership(group_name):
            return
        if self._isolated_cleanup_cancelled():
            return
        try:
            wait_operation(
                groups.begin_delete(
                    group_name, lisa_isolated_delete=True, retry_total=0
                ),
                time_out=1800,
                failure_identity=(
                    f"delete isolated bootstrap resource group {group_name}"
                ),
            )
        except _IsolatedDeleteCancelled:
            pass

    def get_shared_resource_group_name(self) -> str:
        return self._azure_runbook.shared_resource_group_name

    def get_shared_storage_account_name(self, location: str, type_: str = "s") -> str:
        namespace = self.get_shared_resource_group_name()
        suffix = hashlib.sha256(f"{namespace}/{location}".encode()).hexdigest()[:18]
        return f"lisa{type_}{suffix}"

    def get_vhd_details(self, vhd_path: str) -> Any:
        matched = STORAGE_CONTAINER_BLOB_PATTERN.match(vhd_path)
        assert matched, f"fail to get matched info from {vhd_path}"
        account_name = matched.group("sc")
        try:
            account = get_storage_client(
                self.credential, self.subscription_id, self.cloud
            ).storage_accounts.get_properties(
                self.get_shared_resource_group_name(), account_name
            )
        except ResourceNotFoundError:
            return None
        return {
            "location": account.location,
            "resource_group_name": self.get_shared_resource_group_name(),
            "account_name": account_name,
            "container_name": matched.group("container"),
            "blob_name": matched.group("blob"),
            "subscription": self.subscription_id,
        }

    def can_reuse_vhd(self, details: Dict[str, Any], location: str) -> bool:
        return bool(
            super().can_reuse_vhd(details, location)
            and details["account_name"]
            == self.get_shared_storage_account_name(location, "t")
        )

    def get_vhd_blob_name(self, vhd_path: str) -> str:
        return hashlib.sha256(vhd_path.encode("utf-8")).hexdigest()
