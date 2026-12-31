# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import uuid
from typing import Any, Dict

from azure.core.exceptions import HttpResponseError
from microsoft.testsuites.vm_extensions.runtime_extensions.common import (
    check_waagent_version_supported,
    create_and_verify_vmaccess_extension_run,
    execute_command,
    retrieve_storage_blob_url,
)
from microsoft.testsuites.vm_extensions.runtime_extensions.windows_common import (
    extension_status,
)
from microsoft.testsuites.vm_extensions.vm_extension_base import VmExtensionTestBase

from lisa import (
    Logger,
    Node,
    TestCaseMetadata,
    TestSuiteMetadata,
    schema,
    simple_requirement,
)
from lisa.environment import Environment, EnvironmentStatus
from lisa.operating_system import BSD
from lisa.sut_orchestrator import AZURE
from lisa.sut_orchestrator.azure.common import AzureNodeSchema
from lisa.sut_orchestrator.azure.features import AzureExtension
from lisa.util import SkippedException


@TestSuiteMetadata(
    area="vm_extension",
    category="functional",
    description="""
    This test suite tests the functionality of the Run Command v2 VM extension.

    It has 12 test cases to verify if RCv2 runs successfully when provided:
        1. Pre-existing available script hardcoded in CRP
        2. Custom shell script
        3. Script with a named parameter
        4. Script with an unnamed parameter
        5. Script with a named protected parameter
        6. Public storage blob uri that points to the script
        7. Storage uri pointing to script without a sas token (should fail)
        8. Storage sas uri that points to script
        9. Command with a timeout of 1 second (should pass)
        10. Command that should take longer than 1 second, but with a
           timeout of 1 second (should fail)
        11. Provided a different valid user to run a command with
        12. Provided a different invalid user to run a command with (should fail)
    """,
    tags=["VM_Extension", "RunCommandHandlerLinux"],
    reuse_deployed_environment=True,
    requirement=simple_requirement(
        environment_status=EnvironmentStatus.Deployed,
        remote_connection_required=False,
        supported_features=[AzureExtension],
        supported_platform_type=[AZURE],
        unsupported_os=[BSD],
    ),
)
class RunCommandV2Tests(VmExtensionTestBase):  # type: ignore[misc]
    PUBLISHER = "Microsoft.CPlat.Core"
    EXTENSION_TYPE = "RunCommandHandlerLinux"
    EXTENSION_KEY = "run_command_v2"
    DEFAULT_VERSION = "1.3"
    SUPPORTS_DELETE = False

    def before_case(self, node: Node, **kwargs: Any) -> None:
        self._check_architecture_supported(node)
        check_waagent_version_supported(node)

    @staticmethod
    def _check_architecture_supported(node: Node) -> None:
        context = node.capability.get_extended_runbook(AzureNodeSchema, AZURE)
        marketplace = context.marketplace
        architecture = marketplace.architecture if marketplace else None
        if architecture != schema.ArchitectureType.Arm64:
            return

        is_mariner = False
        if marketplace:
            is_mariner = any(
                token
                in " ".join(
                    (marketplace.publisher, marketplace.offer, marketplace.sku)
                ).casefold()
                for token in ("mariner", "cblmariner", "azure-linux")
            )
        if is_mariner and context.location in ("centraluseuap", "eastus2euap"):
            return

        raise SkippedException("RunCommandv2 Extension not published on ARM64.")

    @TestCaseMetadata(
        description="""
        Basic boot validation for the Run Command v2 VM extension.

        Installs the extension with a single inline RunShellScript command and no
        script URIs, so it needs no storage account or public blob access. Verifies
        that provisioning succeeds.

        The RunCommand v2 (RunCommandHandlerLinux) extension is managed by the
        Compute Resource Provider and cannot be removed with a normal
        'Delete VM Extension' operation, so no explicit cleanup is done here; the
        resource group teardown removes it.

        The extension publisher and type are read from runbook variables
        (extension_publisher, extension_type), defaulting to the Run Command v2
        extension. The extension_version runbook variable is required; the test
        is skipped if it is not set. The deployed extension is named
        '<publisher>_<extension_type>_boot_validation_test'.
        """,
        priority=5,
        maturity="preview",
    )
    def microsoft_cplat_core_runcommandhandlerlinux_boot_validation_test(
        self, log: Logger, node: Node, variables: Dict[str, Any]
    ) -> None:
        marker = "/tmp/rcv2-boot-validation.txt"
        result = self._install(
            node,
            variables,
            settings={
                "source": {
                    "CommandId": "RunShellScript",
                    "script": f"touch {marker}",
                }
            },
        )
        self._assert_provisioned(result, variables)
        execute_command(marker, 0, node)

    @TestCaseMetadata(
        description="""
        Runs the Run Command v2 VM extension with a pre-existing ifconfig script.
        """,
        priority=1,
    )
    def verify_existing_script_run(
        self,
        log: Logger,
        node: Node,
        variables: Dict[str, Any],
    ) -> None:
        settings = {"source": {"CommandId": "ifconfig"}}

        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings=settings,
        )

    @TestCaseMetadata(
        description="""
        Runs the Run Command v2 VM extension with a custom shell script.
        """,
        priority=3,
    )
    def verify_custom_script_run(
        self,
        log: Logger,
        node: Node,
        variables: Dict[str, Any],
    ) -> None:
        test_file = f"/tmp/{str(uuid.uuid4())}"
        settings = {
            "source": {"CommandId": "RunShellScript", "script": f"touch {test_file}"}
        }

        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings=settings,
            test_file=test_file,
            expected_exit_code=0,
        )

    @TestCaseMetadata(
        description="""
        Runs the Run Command v2 VM extension with a named public parameter
        passed to a custom shell script.
        """,
        priority=3,
    )
    def verify_script_run_with_named_parameter(
        self,
        log: Logger,
        node: Node,
        variables: Dict[str, Any],
    ) -> None:
        env_var_name = "TestVar"
        test_file = "/tmp/rcv2-named.txt"
        settings = {
            "source": {
                "CommandId": "RunShellScript",
                "script": f"touch ${env_var_name}",
            },
            "parameters": [{"Name": env_var_name, "Value": test_file}],
        }

        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings=settings,
            test_file=test_file,
            expected_exit_code=0,
        )

    @TestCaseMetadata(
        description="""
        Runs the Run Command v2 VM extension with an unnamed public parameter
        passed to a custom shell script.
        """,
        priority=3,
    )
    def verify_script_run_with_unnamed_parameter(
        self,
        log: Logger,
        node: Node,
        variables: Dict[str, Any],
    ) -> None:
        test_file = f"/tmp/{uuid.uuid4()}.txt"
        settings = {
            "source": {
                "CommandId": "RunShellScript",
                "script": "touch $1",
            },
            "parameters": [{"Name": "", "Value": test_file}],
        }

        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings=settings,
            test_file=test_file,
            expected_exit_code=0,
        )

    @TestCaseMetadata(
        description="""
        Runs the Run Command v2 VM extension with a named protected parameter
        passed to a custom shell script.
        """,
        priority=3,
    )
    def verify_script_run_with_protected_parameter(
        self,
        log: Logger,
        node: Node,
        variables: Dict[str, Any],
    ) -> None:
        env_var_name = "ProtectedVar"
        test_file = f"/tmp/{uuid.uuid4()}.txt"
        settings = {
            "source": {
                "CommandId": "RunShellScript",
                "script": f"touch ${env_var_name}",
            },
        }

        protected_settings = {
            "protectedParameters": [{"Name": env_var_name, "Value": test_file}],
        }

        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings=settings,
            protected_settings=protected_settings,
            test_file=test_file,
            expected_exit_code=0,
        )

    @TestCaseMetadata(
        description="""
        Runs the Run Command v2 VM extension with a public uri pointing to the
        script in blob storage.

        Downgrading priority from 3 to 5. Due to the requirement for blob public access,
        which is restricted for security reasons.
        """,
        priority=5,
        maturity="preview",
    )
    def verify_public_uri_script_run(
        self,
        log: Logger,
        node: Node,
        environment: Environment,
        variables: Dict[str, Any],
    ) -> None:
        container_name = "rcv2lisa-public"
        blob_name = "public.sh"
        test_file = "/tmp/rcv2-public.txt"
        blob_url = retrieve_storage_blob_url(
            node=node,
            environment=environment,
            container_name=container_name,
            blob_name=blob_name,
            test_file=test_file,
        )

        settings = {
            "source": {
                "CommandId": "RunShellScript",
                "scriptUri": blob_url,
            },
        }

        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings=settings,
            test_file=test_file,
            expected_exit_code=0,
        )

    @TestCaseMetadata(
        description="""
        Runs the Run Command v2 VM extension with a private storage uri pointing
        to the script in blob storage. No sas token provided, should fail.
        """,
        priority=3,
    )
    def verify_private_uri_script_run_failed(
        self,
        log: Logger,
        node: Node,
        environment: Environment,
        variables: Dict[str, Any],
    ) -> None:
        container_name = "rcv2lisa"
        blob_name = "no-sas.sh"
        test_file = "/tmp/rcv2-no-sas.txt"
        blob_url = retrieve_storage_blob_url(
            node=node,
            environment=environment,
            container_name=container_name,
            blob_name=blob_name,
            test_file=test_file,
        )

        settings = {
            "source": {
                "CommandId": "RunShellScript",
                "scriptUri": blob_url,
            },
        }

        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings=settings,
            test_file=test_file,
            expected_exit_code=2,
        )

    @TestCaseMetadata(
        description="""
        Runs the Run Command v2 VM extension with a storage sas uri pointing
        to the script in blob storage.
        """,
        priority=3,
    )
    def verify_sas_uri_script_run(
        self,
        log: Logger,
        node: Node,
        environment: Environment,
        variables: Dict[str, Any],
    ) -> None:
        container_name = "rcv2lisa"
        blob_name = "sas.sh"
        test_file = "/tmp/rcv2-sas.txt"
        blob_url = retrieve_storage_blob_url(
            node=node,
            environment=environment,
            container_name=container_name,
            blob_name=blob_name,
            test_file=test_file,
            is_sas=True,
        )

        settings = {
            "source": {
                "CommandId": "RunShellScript",
                "scriptUri": blob_url,
            },
        }

        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings=settings,
            test_file=test_file,
            expected_exit_code=0,
        )

    @TestCaseMetadata(
        description="""
        Runs the Run Command v2 VM extension with a timeout of 0.1 seconds.
        """,
        priority=3,
    )
    def verify_script_run_with_timeout(
        self,
        log: Logger,
        node: Node,
        variables: Dict[str, Any],
    ) -> None:
        test_file = f"/tmp/{uuid.uuid4()}.txt"
        settings = {
            "source": {
                "CommandId": "RunShellScript",
                "script": f"sleep 0.1; touch {test_file}",
            },
            "timeoutInSeconds": 1,
        }

        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings=settings,
            test_file=test_file,
            expected_exit_code=0,
        )

    @TestCaseMetadata(
        description="""
        Runs the Run Command v2 VM extension with a timeout of 1 second.
        """,
        priority=3,
    )
    def verify_script_run_with_timeout_failed(
        self,
        log: Logger,
        node: Node,
        variables: Dict[str, Any],
    ) -> None:
        test_file = f"/tmp/{uuid.uuid4()}.txt"
        settings = {
            "source": {
                "CommandId": "RunShellScript",
                "script": f"sleep 1.5; touch {test_file}",
            },
            "timeoutInSeconds": 1,
        }

        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings=settings,
            test_file=test_file,
            expected_exit_code=2,
        )

    @TestCaseMetadata(
        description="""
        Runs the Run Command v2 VM extension with a different valid user on the VM.
        """,
        priority=3,
    )
    def verify_script_run_with_valid_user(
        self,
        log: Logger,
        node: Node,
        variables: Dict[str, Any],
    ) -> None:
        username = "vmaccessuser-valid"
        password = str(uuid.uuid4())
        protected_settings = {"username": username, "password": password}

        # Creates a user with given username and password on test VM
        create_and_verify_vmaccess_extension_run(
            node=node, protected_settings=protected_settings
        )

        test_file = "/tmp/rcv2-runas-valid.txt"
        settings = {
            "source": {
                "CommandId": "RunShellScript",
                "script": f"touch {test_file}",
            },
            "runAsUser": username,
        }

        protected_settings = {"runAsPassword": password}

        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings=settings,
            protected_settings=protected_settings,
            test_file=test_file,
            expected_exit_code=0,
        )

    @TestCaseMetadata(
        description="""
        Runs the Run Command v2 VM extension with a different invalid user on the VM.
        """,
        priority=3,
    )
    def verify_script_run_with_invalid_user(
        self,
        log: Logger,
        node: Node,
        variables: Dict[str, Any],
    ) -> None:
        username = "vmaccessuser-valid"
        invalid_username = "vmaccessuser-invalid"
        password = str(uuid.uuid4())
        protected_settings = {"username": username, "password": password}

        # Creates a user with given username and password on test VM
        create_and_verify_vmaccess_extension_run(
            node=node, protected_settings=protected_settings
        )

        test_file = "/tmp/rcv2-runas-invalid.txt"
        settings = {
            "source": {
                "CommandId": "RunShellScript",
                "script": f"touch {test_file}",
            },
            "runAsUser": invalid_username,
        }

        protected_settings = {"runAsPassword": password}

        self._create_and_verify_extension_run(
            node=node,
            variables=variables,
            settings=settings,
            protected_settings=protected_settings,
            test_file=test_file,
            expected_exit_code=2,
        )

    @TestCaseMetadata(
        description="Capture stdout/stderr and complete an ordinary command failure.",
        priority=3,
    )
    def verify_output_and_script_failure(
        self, node: Node, variables: Dict[str, Any]
    ) -> None:
        marker = uuid.uuid4().hex
        settings = {
            "source": {
                "CommandId": "RunShellScript",
                "script": f"echo {marker}-stdout; echo {marker}-stderr >&2; exit 23",
            }
        }
        self._create_and_verify_extension_run(
            node=node, variables=variables, settings=settings
        )
        _, status = extension_status(node.features[AzureExtension], self.extension_name)
        assert f"{marker}-stdout" in status, status
        assert f"{marker}-stderr" in status, status

    @TestCaseMetadata(
        description="Return after async execution starts and finish in the guest.",
        priority=3,
    )
    def verify_async_execution(self, node: Node, variables: Dict[str, Any]) -> None:
        test_file = f"/tmp/rcv2-async-{uuid.uuid4().hex}.txt"
        settings = {
            "asyncExecution": True,
            "source": {
                "CommandId": "RunShellScript",
                "script": f"sleep 2; touch {test_file}",
            },
        }
        self._create_and_verify_extension_run(
            node=node, variables=variables, settings=settings
        )
        execute_command(test_file, 0, node)

    @TestCaseMetadata(
        description="Reject empty and malformed Run Command v2 configuration.",
        priority=3,
    )
    def verify_invalid_configuration(
        self, node: Node, variables: Dict[str, Any]
    ) -> None:
        for settings in ({}, {"source": {"badElement": "invalid"}}):
            try:
                self._install(node, variables, settings=settings)
            except HttpResponseError:
                continue
            _, status = extension_status(
                node.features[AzureExtension], self.extension_name
            )
            assert "failed" in status.casefold(), status
