# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import base64
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import PurePosixPath
from typing import Optional

from assertpy.assertpy import assert_that
from azure.core.exceptions import (
    AzureError,
    HttpResponseError,
    ResourceNotFoundError,
    ServiceRequestError,
    ServiceResponseError,
)
from azure.mgmt.compute import ComputeManagementClient

from lisa import (
    Environment,
    Logger,
    Node,
    TestCaseMetadata,
    TestSuite,
    TestSuiteMetadata,
    simple_requirement,
)
from lisa.features.security_profile import CvmDisabled
from lisa.operating_system import BSD, Debian, Windows
from lisa.sut_orchestrator import AZURE, BAREMETAL
from lisa.sut_orchestrator.azure.common import (
    AzureNodeSchema,
    get_compute_client,
    get_node_context,
    wait_operation,
)
from lisa.sut_orchestrator.azure.features import AzureExtension
from lisa.sut_orchestrator.azure.platform_ import AzurePlatform
from lisa.testsuite import TestResult
from lisa.tools.chmod import Chmod
from lisa.tools.chown import Chown
from lisa.tools.find import Find
from lisa.tools.python import Pip, Python
from lisa.tools.whoami import Whoami
from lisa.util import LisaTimeoutException, create_timer
from lisa.util.parallel import check_cancelled


@TestSuiteMetadata(
    area="vm_extension",
    category="functional",
    description="Test for VMSnapshot extension",
    tags=["VM_Extension"],
    requirement=simple_requirement(
        unsupported_os=[], supported_features=[CvmDisabled()]
    ),
)
class VmSnapsotLinuxBVTExtension(TestSuite):
    @TestCaseMetadata(
        description="""
        Create a restore point collection for the virtual machine.
        Create application consistent restore point on the restore point
        collection.
        Validate response of the restore point for validity.
        Retry VM-change conflicts only after confirming rejection or failure.
        """,
        priority=1,
        requirement=simple_requirement(
            supported_features=[AzureExtension, CvmDisabled()],
            unsupported_platform_type=[BAREMETAL],
        ),
        tags=["microsoft.azure.recoveryservices.vmsnapshotlinux"],
    )
    def verify_vmsnapshot_extension(
        self, log: Logger, node: Node, environment: Environment
    ) -> None:
        self._verify_vmsnapshot_extension(log, node, environment)

    @TestCaseMetadata(
        description="""
        Create a restore point for a Windows VM, which makes Azure install
        Microsoft.Azure.RecoveryServices.VMSnapshot in the guest. Validate the
        restore point succeeds and the handler is installed under
        C:\\Packages\\Plugins. Azure does not list this handler as a VM
        extension resource.
        """,
        priority=1,
        requirement=simple_requirement(
            supported_features=[AzureExtension, CvmDisabled()],
            supported_os=[Windows],
            supported_platform_type=[AZURE],
        ),
        tags=["microsoft.azure.recoveryservices.vmsnapshot"],
    )
    def verify_vmsnapshot_extension_windows(
        self, log: Logger, node: Node, environment: Environment
    ) -> None:
        self._verify_vmsnapshot_extension(log, node, environment)
        result = node.execute(
            "powershell.exe -NoProfile -NonInteractive -Command "
            r'"Get-ChildItem C:\Packages\Plugins\Microsoft.Azure.RecoveryServices.'
            r"VMSnapshot -Directory -ErrorAction SilentlyContinue "
            r'| Select-Object -ExpandProperty Name"',
            timeout=60,
        )
        versions = [
            line.strip()
            for line in result.stdout.splitlines()
            if re.fullmatch(r"\d+(\.\d+)+", line.strip())
        ]
        assert_that(versions).described_as(
            "Expected Microsoft.Azure.RecoveryServices.VMSnapshot to be installed "
            r"under C:\Packages\Plugins after the restore point"
        ).is_not_empty()
        log.info(f"VMSnapshot handler versions installed: {versions}")

    def _wait_for_restore_point(
        self,
        log: Logger,
        client: ComputeManagementClient,
        resource_group_name: str,
        restore_point_collection: str,
        restore_point: str,
        *,
        submission_rejected: bool,
    ) -> str:
        timer = create_timer()
        state = "Unknown"
        while timer.elapsed(stop=False) < 900:
            check_cancelled()
            try:
                response = client.restore_points.get(
                    resource_group_name=resource_group_name,
                    restore_point_collection_name=restore_point_collection,
                    restore_point_name=restore_point,
                    expand=None,
                )
            except ResourceNotFoundError:
                state = "NotFound"
                if submission_rejected:
                    return state
            else:
                submission_rejected = False
                state = response.provisioning_state or "Unknown"
                if state == "Succeeded":
                    mode = response.consistency_mode
                    log.info(f"restore point {restore_point} created with mode {mode}")
                    assert_that(mode, "Restore point consistency mode").is_in(
                        "FileSystemConsistent", "ApplicationConsistent"
                    )
                    return state
                if state in ("Failed", "Canceled"):
                    return state
            log.info(f"restore point {restore_point} status: {state}")
            time.sleep(2)
        raise LisaTimeoutException(
            f"Restore point {restore_point} did not reach a terminal state "
            f"within 900 seconds (last state: {state})."
        )

    @TestCaseMetadata(
        description="""
        Runs a script on the VM
        The script takes the responsibility of distinguishing the various ditros into
        supported or unsupported for selective billing feature.
        The test would be passed in both the cases, just that the information helps in
        clearly classifying the distro, when the test runs on various distros.
        """,
        priority=2,
        requirement=simple_requirement(
            supported_features=[AzureExtension, CvmDisabled()],
            unsupported_os=[BSD, Windows],
            unsupported_platform_type=[BAREMETAL],
        ),
    )
    def verify_exclude_disk_support_restore_point(
        self,
        log: Logger,
        node: Node,
        environment: Environment,
        result: TestResult,
    ) -> None:
        # Any extension will do, use CustomScript for convenience.
        # This test would only run when extension is installed already else will
        # triggere a retsore point that helps in installing the extension on the VM
        # Copy the local files into the VM.
        # Move the files to the extension directory
        # Give the execution permissions to the files
        # Run the files
        # Validate the results
        extension_dir = self._find_extension_dir(node)
        if extension_dir == "":
            self._verify_vmsnapshot_extension(log, node, environment)
            trial = 0
            while trial < 3:
                time.sleep(2)
                extension_dir = self._find_extension_dir(node)
                if extension_dir == "":
                    trial = trial + 1
                else:
                    break

        # installing all the required packages
        # install python3
        python = node.tools[Python]
        if isinstance(node.os, Debian):
            package_name = "python3-mock"
            node.os.install_packages(package_name)
        else:
            # install pip
            pip = node.tools[Pip]
            pip.install_packages("mock")

        # copy the file into the vm
        self._copy_to_node(node, "handle.txt")
        assert extension_dir, "Unable to find the extension directory."

        # moving the handle_test.py file to extension directory
        script = (
            "#!/bin/sh\n"
            f"mv {node.working_path}/handle.txt {extension_dir}/main/handle_test.py"
        )
        script_base64 = base64.b64encode(bytes(script, "utf-8")).decode("utf-8")
        settings = {"script": script_base64}
        extension = node.features[AzureExtension]
        extension.create_or_update(
            name="CustomScript",
            publisher="Microsoft.Azure.Extensions",
            type_="CustomScript",
            type_handler_version="2.1",
            auto_upgrade_minor_version=True,
            settings=settings,
        )
        log.info(f"extension_directory: {extension_dir}")
        # give the execution permissions to the file
        file_path = f"{extension_dir}/main/handle_test.py"
        permissions = "777"
        node.tools[Chmod].chmod(path=file_path, permission=permissions, sudo=True)
        username = node.tools[Whoami].get_username()
        node.tools[Chown].change_owner(
            PurePosixPath(extension_dir), user=username, recurse=True
        )
        # execute the file
        script_result = python.run(
            f"{extension_dir}/main/handle_test.py", sudo=True, shell=True
        )
        log.info(f"The script returned {script_result.stdout}")
        if "True" in script_result.stdout:
            # isSizeComputationFailed flag is set to True.
            result.information["selective_billing_support"] = False
            log.info(
                "unsupported distro as it do not have few of the modules "
                "like lsblk, lsscsi not pre-installed"
            )
        else:
            result.information["selective_billing_support"] = True
            log.info("supported distro")

    def _verify_vmsnapshot_extension(
        self, log: Logger, node: Node, environment: Environment
    ) -> None:
        unique_name = str(uuid.uuid4())
        node_context = get_node_context(node)
        resource_group_name = node_context.resource_group_name
        vm_name = node_context.vm_name
        node_capability = node.capability.get_extended_runbook(AzureNodeSchema, AZURE)
        location = node_capability.location
        restore_point_collection = "rpc_" + unique_name
        assert environment.platform
        platform: AzurePlatform = environment.platform  # type: ignore
        assert isinstance(platform, AzurePlatform)
        sub_id = platform.subscription_id
        # creating restore point collection
        client = get_compute_client(platform)
        response = client.restore_point_collections.create_or_update(
            resource_group_name=resource_group_name,
            restore_point_collection_name=restore_point_collection,
            parameters={
                "location": location,
                "properties": {
                    "source": {
                        "id": f"/subscriptions/{sub_id}/resourceGroups/"
                        f"{resource_group_name}/providers/Microsoft.Compute/"
                        f"virtualMachines/{vm_name}"
                    }
                },
            },
        )
        log.info("restore point collection created")
        rpc_status = response.provisioning_state
        assert_that(rpc_status, "RPC creation failed").is_equal_to("Succeeded")
        max_attempts = 10
        retry_delay = 30
        for attempt in range(1, max_attempts + 1):
            check_cancelled()
            restore_point = "rp_" + datetime.now().strftime("%Y-%m-%d-%H-%M-%S")
            conflict = self._create_restore_point(
                log,
                client,
                resource_group_name,
                restore_point_collection,
                restore_point,
            )
            if conflict is None:
                return
            if attempt == max_attempts:
                raise AssertionError(
                    f"Restore point creation failed after {max_attempts} attempts "
                    f"due to conflicting VM changes. Last error: {conflict}"
                ) from conflict
            log.info(
                f"restore point {restore_point} was rejected or failed due to a VM "
                f"change conflict, attempt {attempt}/{max_attempts}, "
                f"retrying in {retry_delay}s: {conflict}"
            )
            time.sleep(retry_delay)

    def _create_restore_point(
        self,
        log: Logger,
        client: ComputeManagementClient,
        resource_group_name: str,
        restore_point_collection: str,
        restore_point: str,
    ) -> Optional[HttpResponseError]:
        poller = None
        operation_error: Optional[Exception] = None
        conflict: Optional[HttpResponseError] = None
        submission_rejected = False
        try:
            # Do not let the SDK replay a PUT whose outcome is unknown.
            poller = client.restore_points.begin_create(
                resource_group_name=resource_group_name,
                restore_point_collection_name=restore_point_collection,
                restore_point_name=restore_point,
                parameters={},
                retry_total=0,
            )
            wait_operation(poller, time_out=600)
        except HttpResponseError as error:
            status_code = error.status_code
            if "Changes were made to the Virtual Machine" in str(error):
                conflict = error
                submission_rejected = (
                    poller is None
                    and status_code == 409
                    and error.response is not None
                    and error.response.request.method == "PUT"
                )
            elif status_code is not None and status_code != 408 and status_code < 500:
                raise
            operation_error = error
        except (
            LisaTimeoutException,
            ServiceRequestError,
            ServiceResponseError,
        ) as error:
            operation_error = error

        if operation_error is not None:
            log.info(f"Checking restore point {restore_point} after: {operation_error}")
        try:
            state = self._wait_for_restore_point(
                log,
                client,
                resource_group_name,
                restore_point_collection,
                restore_point,
                submission_rejected=submission_rejected,
            )
        except (AzureError, LisaTimeoutException, AssertionError) as error:
            if operation_error is not None:
                raise error from operation_error
            raise

        if state == "Succeeded":
            return None
        if conflict is not None and (
            state == "Failed" or (submission_rejected and state == "NotFound")
        ):
            return conflict
        raise AssertionError(
            f"Restore point {restore_point} finished with status {state}."
        ) from operation_error

    def _find_extension_dir(self, node: Node) -> str:
        startpath = node.get_pure_path("/var/lib/waagent/")
        namepattern = "Microsoft.Azure.RecoveryServices.VMSnapshotLinux-1.0.*"
        sudo = True
        find_tool = node.tools[Find]
        file_list = find_tool.find_files(
            start_path=startpath, name_pattern=namepattern, sudo=sudo
        )
        extension_directory = ""
        if len(file_list) == 1:
            extension_directory = file_list[0]
        return extension_directory

    def _copy_to_node(self, node: Node, filename: str) -> None:
        f_name = node.working_path / filename
        temp_file = PurePosixPath(filename)
        file_path = node.get_pure_path(
            os.path.join((os.path.dirname(__file__)), "scripts", temp_file)
        )
        node.shell.copy(file_path, f_name)
