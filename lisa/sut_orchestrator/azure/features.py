# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
import asyncio
import copy
import json
import re
import string
import time
from dataclasses import dataclass, field
from enum import Enum
from functools import partial
from pathlib import Path
from random import randint
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    List,
    Optional,
    Pattern,
    Tuple,
    Type,
    Union,
    cast,
)

import websockets
from assertpy import assert_that
from azure.core.exceptions import (
    ClientAuthenticationError,
    HttpResponseError,
    ResourceExistsError,
    ResourceNotFoundError,
    map_error,
)
from azure.mgmt.compute.models import (
    DiskCreateOption,
    DiskCreateOptionTypes,
    HardwareProfile,
    NetworkInterfaceReference,
    VirtualMachineExtension,
    VirtualMachineUpdate,
)
from azure.mgmt.core.exceptions import ARMErrorFormat
from azure.mgmt.network.models import RouteTable
from azure.mgmt.serialconsole import MicrosoftSerialConsoleClient
from azure.mgmt.serialconsole.models import SerialPort, SerialPortState
from azure.mgmt.serialconsole.operations import SerialPortsOperations
from dataclasses_json import dataclass_json
from retry import retry

from lisa import Logger, features, schema, search_space
from lisa.environment import Environment
from lisa.feature import Feature, get_feature_settings_by_name
from lisa.features.availability import AvailabilityType
from lisa.features.gpu import ComputeSDK
from lisa.features.hibernation import HibernationSettings
from lisa.features.resize import ResizeAction
from lisa.features.security_profile import (
    FEATURE_NAME_SECURITY_PROFILE,
    SecurityProfileType,
)
from lisa.features.startstop import VMStatus
from lisa.node import Node, RemoteNode
from lisa.operating_system import BSD, CBLMariner, Redhat, Suse, Ubuntu
from lisa.search_space import RequirementMethod, decode_set_space_by_type
from lisa.secret import add_secret
from lisa.tools import (
    Cat,
    Curl,
    Dmesg,
    Find,
    IpInfo,
    Ls,
    Lsblk,
    Lspci,
    Modprobe,
    Nvmecli,
    Rm,
    Sed,
)
from lisa.tools.echo import Echo
from lisa.tools.kernel_config import KernelConfig
from lisa.tools.lsblk import DiskInfo
from lisa.util import (
    LisaException,
    LisaTimeoutException,
    NotMeetRequirementException,
    SkippedException,
    UnsupportedOperationException,
    check_till_timeout,
    constants,
    field_metadata,
    find_patterns_in_lines,
    generate_random_chars,
    get_matched_str,
    set_filtered_fields,
)

if TYPE_CHECKING:
    from .platform_ import AzurePlatform

from lisa.util.perf_timer import create_timer

from .. import AZURE
from .common import (
    AvailabilityArmParameter,
    AzureArmParameter,
    AzureCapability,
    AzureImageSchema,
    AzureNodeSchema,
    DiskPlacementType,
    check_or_create_storage_account,
    create_update_private_dns_zone_groups,
    create_update_private_endpoints,
    create_update_private_zones,
    create_update_record_sets,
    create_update_virtual_network_links,
    delete_file_share,
    delete_private_dns_zone_groups,
    delete_private_endpoints,
    delete_private_zones,
    delete_record_sets,
    delete_storage_account,
    delete_virtual_network_links,
    find_by_name,
    get_compute_client,
    get_disk_placement_priority,
    get_network_client,
    get_node_context,
    get_or_create_file_share,
    get_primary_ip_addresses,
    get_storage_client,
    get_storage_credential,
    get_virtual_networks,
    get_vm,
    global_credential_access_lock,
    is_cloud_init_enabled,
    save_console_log,
    wait_operation,
)
from .tools import Waagent

HTTP_TOO_MANY_REQUESTS = 429


class AzureFeatureMixin:
    def _initialize_information(self, node: Node) -> None:
        node_context = get_node_context(node)
        self._vm_name = node_context.vm_name
        self._resource_group_name = node_context.resource_group_name


class StartStop(AzureFeatureMixin, features.StartStop):
    azure_vm_status_map = {
        "VM deallocated": VMStatus.Deallocated,
        "VM running": VMStatus.Running,
        "Provisioning succeeded": VMStatus.ProvisionSucceeded,
        # Add more Azure-specific mappings as needed
    }

    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        return schema.FeatureSettings.create(cls.name())

    def _stop(
        self,
        wait: bool = True,
        state: features.StopState = features.StopState.Shutdown,
    ) -> None:
        if state == features.StopState.Hibernate:
            self._execute(wait, "begin_deallocate", hibernate=True)
        else:
            self._execute(wait, "begin_deallocate")

    def _start(self, wait: bool = True) -> None:
        self._execute(wait, "begin_start")
        # on the Azure platform, after stop, start vm
        # the public ip address will change, so reload here
        self._node = cast(RemoteNode, self._node)
        platform: AzurePlatform = self._platform  # type: ignore

        public_ip, private_ip = get_primary_ip_addresses(
            platform, self._resource_group_name, get_vm(platform, self._node)
        )
        node_info = self._node.connection_info
        node_info[constants.ENVIRONMENTS_NODES_REMOTE_PUBLIC_ADDRESS] = public_ip
        node_info[constants.ENVIRONMENTS_NODES_REMOTE_ADDRESS] = private_ip
        node_info[
            constants.ENVIRONMENTS_NODES_REMOTE_USE_PUBLIC_ADDRESS
        ] = platform._azure_runbook.use_public_address
        self._node.set_connection_info(**node_info)
        self._node._is_initialized = False
        self._node.initialize()

    def _restart(self, wait: bool = True) -> None:
        self._execute(wait, "begin_restart")

    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        super()._initialize(*args, **kwargs)
        self._initialize_information(self._node)

    def _execute(self, wait: bool, operator: str, **kwargs: Any) -> None:
        platform: AzurePlatform = self._platform  # type: ignore
        # The latest version may not be deployed to server side, use specified version.
        compute_client = get_compute_client(platform, api_version="2021-07-01")
        operator_method = getattr(compute_client.virtual_machines, operator)
        operation = operator_method(
            resource_group_name=self._resource_group_name,
            vm_name=self._vm_name,
            **kwargs,
        )
        if wait:
            wait_operation(operation, failure_identity="Start/Stop")

    def get_status(self) -> VMStatus:
        try:
            platform: AzurePlatform = self._platform  # type: ignore
            compute_client = get_compute_client(platform)
            status = (
                compute_client.virtual_machines.get(
                    self._resource_group_name, self._vm_name, expand="instanceView"
                )
                .instance_view.statuses[1]
                .display_status
            )
            assert isinstance(status, str), f"actual: {type(status)}"
            assert self.azure_vm_status_map.get(status) is not None, "unknown vm status"
            return cast(VMStatus, self.azure_vm_status_map.get(status))
        except Exception as e:
            raise LisaException(f"fail to get status of vm {self._vm_name}") from e


class FixedSerialPortsOperations(SerialPortsOperations):  # type: ignore
    def connect(
        self,
        resource_group_name,  # type: str
        resource_provider_namespace,  # type: str
        parent_resource_type,  # type: str
        parent_resource,  # type: str
        serial_port,  # type: str
        **kwargs,  # type: Any
    ) -> Any:
        """Connect to serial port of the target resource.
        This class overrides the Serial Ports Operations class since this package
        is incorrectly sending the POST request. It's missing the "content-type"
        field.
        """
        cls = kwargs.pop("cls", None)
        error_map = {
            401: ClientAuthenticationError,
            404: ResourceNotFoundError,
            409: ResourceExistsError,
        }
        error_map.update(kwargs.pop("error_map", {}))
        api_version = "2018-05-01"
        accept = "application/json"
        content_type = accept

        # Construct URL
        url = self.connect.metadata["url"]  # type: ignore
        path_format_arguments = {
            "resourceGroupName": self._serialize.url(
                "resource_group_name", resource_group_name, "str"
            ),
            "resourceProviderNamespace": self._serialize.url(
                "resource_provider_namespace", resource_provider_namespace, "str"
            ),
            "parentResourceType": self._serialize.url(
                "parent_resource_type", parent_resource_type, "str", skip_quote=True
            ),
            "parentResource": self._serialize.url(
                "parent_resource", parent_resource, "str"
            ),
            "serialPort": self._serialize.url("serial_port", serial_port, "str"),
            "subscriptionId": self._serialize.url(
                "self._config.subscription_id", self._config.subscription_id, "str"
            ),
        }
        url = self._client.format_url(url, **path_format_arguments)

        # Construct parameters
        query_parameters: Dict[str, Any] = {}
        query_parameters["api-version"] = self._serialize.query(
            "api_version", api_version, "str"
        )

        # Construct headers
        header_parameters: Dict[str, Any] = {}

        # Fix SerialPortsOperations: Add Content-Type header
        header_parameters["Content-Type"] = self._serialize.header(
            "content_type", content_type, "str"
        )
        header_parameters["Accept"] = self._serialize.header("accept", accept, "str")

        request = self._client.post(url, query_parameters, header_parameters)
        pipeline_response = self._client._pipeline.run(request, stream=False, **kwargs)
        response = pipeline_response.http_response

        if response.status_code not in [200]:
            map_error(
                status_code=response.status_code, response=response, error_map=error_map
            )
            raise HttpResponseError(response=response, error_format=ARMErrorFormat)

        deserialized = self._deserialize("SerialPortConnectResult", pipeline_response)

        if cls:
            return cls(pipeline_response, deserialized, {})

        return deserialized

    connect.metadata = {  # type: ignore
        "url": (
            "/subscriptions/{subscriptionId}/"
            "resourcegroups/{resourceGroupName}/"
            "providers/{resourceProviderNamespace}/"
            "{parentResourceType}/{parentResource}/"
            "providers/Microsoft.SerialConsole/"
            "serialPorts/{serialPort}/connect"
        )
    }


class SerialConsole(AzureFeatureMixin, features.SerialConsole):
    RESOURCE_PROVIDER_NAMESPACE = "Microsoft.Compute"
    PARENT_RESOURCE_TYPE = "virtualMachines"
    DEFAULT_SERIAL_PORT_ID = 0

    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        super()._initialize(*args, **kwargs)
        self._initialize_information(self._node)
        self._serial_console_initialized: bool = False

    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        return schema.FeatureSettings.create(cls.name())

    @retry(tries=3, delay=5)  # type: ignore
    def write(self, data: str) -> None:
        # websocket connection is not stable, so we need to retry
        try:
            self._write(data)
            return
        except websockets.ConnectionClosed as e:
            # If the connection is closed, we need to reconnect
            self._log.debug(f"Connection closed on read serial console: {e}")
            self._ws = None
            self._get_connection()
            raise e

    @retry(tries=3, delay=5)  # type: ignore
    def read(self) -> str:
        # websocket connection is not stable, so we need to retry
        try:
            # run command with timeout
            output = self._read()
            return output
        except websockets.ConnectionClosed as e:
            # If the connection is closed, we need to reconnect
            self._log.debug(f"Connection closed on read serial console: {e}")
            self._ws = None
            self._get_connection()
            raise e

    def close(self) -> None:
        if self._ws is not None:
            self._log.debug("Closing connection to serial console")
            self._get_event_loop().run_until_complete(self._ws.close())
            self._ws = None

    def _get_event_loop(self) -> asyncio.AbstractEventLoop:
        # create asyncio loop if it doesn't exist
        try:
            return asyncio.get_event_loop()
        except RuntimeError:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            return loop

    def _get_connection(self) -> Any:
        if self._ws is None:
            self._log.debug("Creating connection to serial console")
            connection_str = self._get_connection_string()

            # create websocket connection
            ws = self._get_event_loop().run_until_complete(
                websockets.connect(connection_str)
            )

            token = self._get_access_token()
            # add to secret in case it's echo back.
            add_secret(token)
            # send token to auth
            self._get_event_loop().run_until_complete(ws.send(token))

            self._ws = ws

        return self._ws

    def _write(self, cmd: str) -> None:
        self._initialize_serial_console(port_id=self.DEFAULT_SERIAL_PORT_ID)

        # connect to websocket and send command
        ws = self._get_connection()
        self._get_event_loop().run_until_complete(ws.send(cmd))

    def _read(self) -> str:
        self._initialize_serial_console(port_id=self.DEFAULT_SERIAL_PORT_ID)

        # connect to websocket
        ws = self._get_connection()

        # read all the available messages
        output: str = ""
        while True:
            try:
                msg = self._get_event_loop().run_until_complete(
                    asyncio.wait_for(ws.recv(), timeout=10)
                )
                output += msg
            except asyncio.TimeoutError:
                # this implies that the buffer is empty
                break

        # assert isinstance(self._output_string, str)
        if self._output_string in output:
            # implies that the connection was reset
            diff = output[len(self._output_string) :]
            self._output_string: str = output
            return diff
        else:
            self._output_string += output

        return output

    def _get_access_token(self) -> str:
        platform: AzurePlatform = self._platform  # type: ignore
        access_token = platform.credential.get_token(
            "https://management.core.windows.net/.default"
        ).token

        return str(access_token)

    def _get_console_log(self, saved_path: Optional[Path]) -> bytes:
        platform: AzurePlatform = self._platform  # type: ignore
        return save_console_log(
            resource_group_name=self._resource_group_name,
            vm_name=self._vm_name,
            platform=platform,
            log=self._log,
            saved_path=saved_path,
        )

    def _get_connection_string(self) -> str:
        # setup connection string
        connection = self._serial_port_operations.connect(
            resource_group_name=self._resource_group_name,
            resource_provider_namespace=self.RESOURCE_PROVIDER_NAMESPACE,
            parent_resource_type=self.PARENT_RESOURCE_TYPE,
            parent_resource=self._vm_name,
            serial_port=self._serial_port.name,
        )
        return str(connection.connection_string)

    def _initialize_serial_console(self, port_id: int) -> None:
        if self._serial_console_initialized:
            return

        platform: AzurePlatform = self._platform  # type: ignore
        with global_credential_access_lock:
            self._serial_console_client = MicrosoftSerialConsoleClient(
                credential=platform.credential, subscription_id=platform.subscription_id
            )
            self._serial_port_operations: FixedSerialPortsOperations = (
                FixedSerialPortsOperations(
                    self._serial_console_client._client,
                    self._serial_console_client._config,
                    self._serial_console_client._serialize,
                    self._serial_console_client._deserialize,
                )
            )

        # create serial port if not exists
        # list serial ports
        # https://docs.microsoft.com/en-us/python/api/azure-mgmt-serialconsole/azure.mgmt.serialconsole.operations.serialportsoperations?view=azure-python#azure-mgmt-serialconsole-operations-serialportsoperations-list
        serial_ports = self._serial_port_operations.list(
            resource_group_name=self._resource_group_name,
            resource_provider_namespace=self.RESOURCE_PROVIDER_NAMESPACE,
            parent_resource_type=self.PARENT_RESOURCE_TYPE,
            parent_resource=self._vm_name,
        )
        serial_port_ids = [int(port.name) for port in serial_ports.value]

        if port_id not in serial_port_ids:
            self._serial_port: SerialPort = self._serial_port_operations.create(
                resource_group_name=self._resource_group_name,
                resource_provider_namespace=self.RESOURCE_PROVIDER_NAMESPACE,
                parent_resource_type=self.PARENT_RESOURCE_TYPE,
                parent_resource=self._vm_name,
                serial_port=port_id,
                parameters=SerialPort(state=SerialPortState.ENABLED),
            )
        else:
            self._serial_port = [
                serialport
                for serialport in serial_ports.value
                if int(serialport.name) == port_id
            ][0]

        self._log.debug(f"Serial port {port_id} is enabled: {self._serial_port}")

        # setup shared web socket connection variable
        self._ws = None

        # setup output buffer
        self._output_string = ""

        # mark serial console as initialized
        self._serial_console_initialized = True


class Gpu(AzureFeatureMixin, features.Gpu):
    # refer https://learn.microsoft.com/en-us/azure/virtual-machines/linux/n-series-driver-setup#nvidia-grid-drivers # noqa: E501
    # grid vm sizes NV, NVv3, NCasT4v3, NVadsA10 v5
    _grid_supported_skus = re.compile(
        r"^(Standard_NV[\d]+(s_v3)?$|Standard_NC[\d]+as_T4_v3|"
        r"Standard_NV[\d]+ad(ms|s)_A10_v5)",
        re.I,
    )
    # refer https://learn.microsoft.com/en-us/azure/virtual-machines/linux/azure-n-series-amd-gpu-driver-linux-installation-guide # noqa: E501
    # - NGads V620 Series: Standard_NG[^_]+_V620_v[0-9]+
    # - NVads V710 Series: Standard_NV[^_]+ads_V710_v[0-9]+
    # - NVv4 Series: Standard_NV[^_]+_v4
    # - NDisr MI300X Series: Standard_ND[^_]+isr_MI300X_v[0-9]+
    _amd_supported_skus = re.compile(
        r"^(Standard_NG[^_]+_V620_v[0-9]+|"
        r"Standard_NV[^_]+ads_V710_v[0-9]+|"
        r"Standard_NV[^_]+_v4|"
        r"Standard_ND[^_]+isr_MI300X_v[0-9]+)$",
        re.I,
    )

    _grid_supported_distros: Dict[Any, List[str]] = {
        Redhat: ["7.9.0", "8.6.0", "8.8.0"],
        Ubuntu: ["20.4.0", "22.4.0"],
    }
    _gpu_extension_template = """
        {
        "name": "[concat(parameters('nodes')[copyIndex('vmCopy')]['name'], '/gpu-extension')]",
        "type": "Microsoft.Compute/virtualMachines/extensions",
        "apiVersion": "2015-06-15",
        "location": "[parameters('nodes')[copyIndex('vmCopy')]['location']]",
        "copy": {
            "name": "vmCopy",
            "count": "[variables('node_count')]"
        },
        "dependsOn": [
            "[concat('Microsoft.Compute/virtualMachines/', parameters('nodes')[copyIndex('vmCopy')]['name'])]"
        ]
    }
    """  # noqa: E501
    _gpu_extension_nvidia_properties = json.loads(
        """
        {
            "publisher": "Microsoft.HpcCompute",
            "type": "NvidiaGpuDriverLinux",
            "typeHandlerVersion": "1.8",
            "autoUpgradeMinorVersion": true,
            "settings": {
            }
        }
    """
    )

    def is_supported(self) -> bool:
        # TODO: The GPU Feature is supposed to handle cloud related
        # requirements. The OS related dependencies should be
        # moved to gpu_drivers and smi tools.
        node = self._node
        supported = False
        if isinstance(node.os, Redhat):
            supported = node.os.information.version >= "7.0.0"
        elif isinstance(node.os, Ubuntu):
            supported = node.os.information.version >= "16.0.0"
        elif isinstance(node.os, Suse):
            supported = node.os.information.version >= "15.0.0"
        elif isinstance(node.os, CBLMariner):
            supported = node.os.information.version >= "2.0.0"

        return supported

    def get_supported_driver(self) -> ComputeSDK:
        node_runbook = self._node.capability.get_extended_runbook(
            AzureNodeSchema, AZURE
        )
        if (
            re.match(self._grid_supported_skus, node_runbook.vm_size)
            and self.is_grid_supported_os()
        ):
            return ComputeSDK.GRID
        elif re.match(self._amd_supported_skus, node_runbook.vm_size):
            return ComputeSDK.AMD
        else:
            return ComputeSDK.CUDA

    # GRID driver is supported on a limited number of distros.
    # https://learn.microsoft.com/en-us/azure/virtual-machines/linux/n-series-driver-setup#nvidia-grid-drivers # noqa: E501
    def is_grid_supported_os(self) -> bool:
        distro = type(self._node.os)
        if distro not in self._grid_supported_distros:
            return False
        else:
            version = str(self._node.os.information.version)
            return version in self._grid_supported_distros[distro]

    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        raw_capabilities: Any = kwargs.get("raw_capabilities")
        node_space = kwargs.get("node_space")
        resource_sku: Any = kwargs.get("resource_sku")

        assert isinstance(node_space, schema.NodeSpace), f"actual: {type(node_space)}"

        value = raw_capabilities.get("GPUs", None)
        # refer https://learn.microsoft.com/en-us/azure/virtual-machines/sizes-gpu
        # NVv4 VMs currently support only Windows guest operating system.
        if value and resource_sku.family.casefold() not in ["standardnvsv4family"]:
            node_space.gpu_count = int(value)
            return schema.FeatureSettings.create(cls.name())

        return None

    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        super()._initialize(*args, **kwargs)
        self._initialize_information(self._node)

    def _install_driver_using_platform_feature(self) -> None:
        """
        Install GPU drivers using Azure VM extension.

        Reference:
        https://learn.microsoft.com/en-us/azure/virtual-machines/extensions/hpccompute-gpu-linux
        """
        supported_versions: Dict[Any, List[str]] = {
            Redhat: ["7.9", "8.2"],
            Ubuntu: ["22.04", "24.04"],
        }
        release = self._node.os.information.release
        if release not in supported_versions.get(type(self._node.os), []):
            raise UnsupportedOperationException(
                f"GPU Extension not supported on {self._node.os.name} {release}"
            )
        if type(self._node.os) is Redhat:
            self._node.os.handle_rhui_issue()
        extension = self._node.features[AzureExtension]
        try:
            # type_handler_version 1.8 is the latest version at the time of this change.
            # Below is the command to check available versions in Azure.
            # az vm extension image list `
            #   --publisher Microsoft.HpcCompute `
            #   --name NvidiaGpuDriverLinux `
            #   --location westus2 `
            #   -o table

            result = extension.create_or_update(
                type_="NvidiaGpuDriverLinux",
                publisher="Microsoft.HpcCompute",
                auto_upgrade_minor_version=True,
                settings={},
                type_handler_version="1.8",
            )
        except Exception as e:
            if (
                "'Microsoft.HpcCompute.NvidiaGpuDriverLinux' already added"
                " or specified in input" in str(e)
            ):
                self._log.info("GPU Extension is already added")
                return
            else:
                raise e

        if result["provisioning_state"] == "Succeeded":
            # Close the connection because the extension takes long time
            # to install and ssh connection may get timeout.
            self._node.close()
            return
        else:
            raise LisaException("GPU Extension Provisioning Failed")


class Infiniband(AzureFeatureMixin, features.Infiniband):
    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        raw_capabilities: Any = kwargs.get("raw_capabilities")

        if raw_capabilities.get("RdmaEnabled", None) == "True":
            return schema.FeatureSettings.create(cls.name())

        return None

    def is_over_sriov(self) -> bool:
        lspci = self._node.tools[Lspci]
        device_list = lspci.get_devices()
        return any("Virtual Function" in device.device_info for device in device_list)

    # nd stands for network direct
    # example SKU: Standard_H16mr
    def is_over_nd(self) -> bool:
        dmesg = self._node.tools[Dmesg]
        return "hvnd_try_bind_nic" in dmesg.get_output()

    def setup_rdma(self) -> None:
        ls = self._node.tools[Ls]
        self.is_hpc_image = ls.path_exists(
            "/opt/azurehpc/component_versions.txt"
        ) or ls.path_exists("/opt/azurehpc/component-versions")
        super().setup_rdma()
        waagent = self._node.tools[Waagent]
        devices = self._get_ib_device_names()
        if len(devices) > 1:
            # upgrade waagent to latest version to resolve
            # multiple ib devices not getting ip address issue

            # Upgrade to v2.9.0.4 since the latest v2.9.1.1 version
            # does not successfully assign IP over the IB interface
            waagent.upgrade_from_source("v2.9.0.4")

            # Mark the node as dirty
            self._node.mark_dirty()
        # Update waagent.conf
        sed = self._node.tools[Sed]
        rdma_config = "OS.EnableRDMA=y"
        waagent_config_path = "/etc/waagent.conf"

        # CBLMariner's waagent configuration does not specify OS.EnableRDMA
        # and thus need to manually append it for RDMA support
        if isinstance(self._node.os, CBLMariner):
            # Check whether OS.EnableRDMA=y is already specified
            cat = self._node.tools[Cat]
            if rdma_config not in cat.read(waagent_config_path, sudo=True):
                sed.append(
                    text=rdma_config,
                    file=waagent_config_path,
                    sudo=True,
                )

        sed.substitute(
            regexp=f"# {rdma_config}",
            replacement=rdma_config,
            file=waagent_config_path,
            sudo=True,
        )
        sed.substitute(
            regexp="# AutoUpdate.Enabled=y",
            replacement="AutoUpdate.Enabled=y",
            file=waagent_config_path,
            sudo=True,
        )

        # For systems using the Mellanox inbox driver, need to make sure
        # the following kernel modules are loaded in order to successfully
        # make WALinuxAgent enable RDMA support
        modprobe = self._node.tools[Modprobe]
        for module in ["ib_uverbs", "ib_umad", "rdma_ucm", "ib_ipoib"]:
            if modprobe.module_exists(module):
                modprobe.load(module)

        waagent.restart()

    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        super()._initialize(*args, **kwargs)
        self._initialize_information(self._node)


class NetworkInterface(AzureFeatureMixin, features.NetworkInterface):
    """
    This Network interface feature is mainly to associate Azure
    network interface options settings.
    """

    # ex: 1.1.1.0/24 or 1.2.3.4/32 or 4.0.0.0/8
    __ipv4_mask_check_regex = re.compile(
        r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}/([012][0-9]?|3[012])"
    )

    @classmethod
    def settings_type(cls) -> Type[schema.FeatureSettings]:
        return schema.NetworkInterfaceOptionSettings

    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        super()._initialize(*args, **kwargs)
        self._initialize_information(self._node)
        all_nics = self._get_all_nics()
        # store extra synthetic and sriov nics count
        # in order to restore nics status after testing which needs change nics
        # extra synthetic nics count before testing
        self.origin_extra_synthetic_nics_count = len(
            [
                x
                for x in all_nics
                if x.primary is False and x.enable_accelerated_networking is False
            ]
        )
        # extra sriov nics count before testing
        self.origin_extra_sriov_nics_count = (
            len(all_nics) - self.origin_extra_synthetic_nics_count - 1
        )

    def create_route_table(
        self,
        nic_name: str,
        route_name: str,
        subnet_mask: str,
        dest_hop: str,
        em_first_hop: str = "",
        next_hop_type: str = "",
    ) -> None:
        # some quick checks that the subnet mask looks correct
        check_mask = self.__ipv4_mask_check_regex.match(subnet_mask)
        assert_that(check_mask).described_as(
            "subnet mask should be prefix format X.X.X.X/YY"
        ).is_not_none()

        azure_platform: AzurePlatform = self._platform  # type: ignore
        # Step 1: create the route table, apply comes later.
        route_table = self._do_create_route_table(
            em_first_hop,
            subnet_mask=subnet_mask,
            nic_name=nic_name,
            route_name=route_name,
            next_hop_type=next_hop_type,
            dest_hop=dest_hop,
        )
        # Step 2: Get the virtual networks in the resource group.
        vnets: Dict[str, List[str]] = get_virtual_networks(
            azure_platform, self._resource_group_name
        )
        # get the subnets in the virtual network
        vnet_id = ""
        subnet_ids: List[str] = []
        assert_that(vnets.items()).described_as(
            "There is more than one virtual network in this RG!"
            " This RG is setup is unexpected, test cannot infer which VNET to use."
            "Check if LISA has changed it's test setup logic, verify if the "
            "DPDK test suite needs to be modified."
        ).is_length(1)

        # get the subnets for the virtual network in the test RG.
        # dict will have a single entry, lisa is only creating one vnet per test vm.
        vnet_items: List[Tuple[str, List[str]]] = list(vnets.items())
        vnet_id, subnet_ids = vnet_items[0]
        self._log.debug(f"Found vnet/subnet info: {vnet_id} {subnet_ids}")

        # get the az resource name for the virtual network
        # ex /subscriptions/[sub_id]/resourceGroups/rg_name/providers/...
        #        .../Microsoft.Network/virtualNetworks/lisa-virtualNetwork
        virtual_network_name = vnet_id.split("/")[-1]

        # Step 3: Look for the subnet we'll assign this routing table entry to.
        for subnet in subnet_ids:
            # get the az resource name for the subnet
            # ex /subscriptions/[sub_id]/resourceGroups/rg_name/providers/...
            #     .../subnet_resource_name
            subnet_name = subnet.split("/")[-1]
            # update the subnet, there will only be one since they cannot
            # share address spaces.
            if self._do_update_subnet(
                virtual_network_name=virtual_network_name,
                subnet_name=subnet_name,
                subnet_mask=subnet_mask,
                route_table=route_table,
            ):
                return
        # if we're through the loop and didn't find the subnet, fail
        raise LisaException(
            "routing table was not assigned to any subnet! "
            f"targeted subnet: {subnet_mask} with route table: {route_table}"
        )

    def add_route_to_table(
        self,
        route_name: str,
        subnet_mask: str,
        next_hop_type: str,
        dest_hop: str,
        em_first_hop: str = "",
        route_table_name: str = "",
    ) -> None:
        try:
            # Get platform instance
            platform: AzurePlatform = self._platform  # type: ignore
            network_client = get_network_client(platform)

            # Set up first hop routing rule
            address_prefix = em_first_hop if em_first_hop else subnet_mask

            # Get existing route table
            route_table = network_client.route_tables.get(
                resource_group_name=self._resource_group_name,
                route_table_name=route_table_name,
            )

            # Create new route
            new_route = {
                "name": f"{route_name}-route",
                "properties": {
                    "addressPrefix": address_prefix,
                    "nextHopType": next_hop_type,
                    "nextHopIpAddress": dest_hop,
                },
            }

            # Add new route to existing routes
            if not route_table.routes:
                route_table.routes = []
            route_table.routes.append(new_route)

            # Update route table
            result = network_client.route_tables.begin_create_or_update(
                resource_group_name=self._resource_group_name,
                route_table_name=route_table_name,
                parameters=route_table,
            ).result()

            self._log.info(
                f'Added route "{route_name}" to route table "{route_table_name}"'
                f' with result: "{result}"'
            )

        except Exception as e:
            raise LisaException(
                f"Fail to add route {route_name} to route table {route_table_name}, {e}"
            )

    @retry(HttpResponseError, tries=10, delay=20)  # type: ignore
    def switch_ip_forwarding(self, enable: bool, private_ip_addr: str = "") -> None:
        azure_platform: AzurePlatform = self._platform  # type: ignore
        network_client = get_network_client(azure_platform)
        vm = get_vm(azure_platform, self._node)
        for nic in vm.network_profile.network_interfaces:
            # get nic name from nic id
            # /subscriptions/[subid]/resourceGroups/[rgname]/providers
            # /Microsoft.Network/networkInterfaces/[nicname]
            nic_name = nic.id.split("/")[-1]
            updated_nic = network_client.network_interfaces.get(
                self._resource_group_name, nic_name
            )
            # Since the VM nic and the Azure NIC names won't always match,
            # allow selection by private_ip_address to resolve a NIC in the VM
            # to an azure network interface resource.
            if private_ip_addr and not any(
                [
                    x.private_ip_address == private_ip_addr
                    for x in updated_nic.ip_configurations
                ]
            ):
                # if ip is provided, skip resource which don't match.
                self._log.debug(f"Skipping enable ip forwarding on nic {nic_name}...")
                continue
            if updated_nic.enable_ip_forwarding == enable:
                self._log.debug(
                    f"network interface {nic_name}'s ip forwarding default "
                    f"status [{updated_nic.enable_ip_forwarding}] is "
                    f"consistent with set status [{enable}], no need to update."
                )
            else:
                self._log.debug(
                    f"network interface {nic_name}'s ip forwarding default "
                    f"status [{updated_nic.enable_ip_forwarding}], "
                    f"now set its status into [{enable}]."
                )
                updated_nic.enable_ip_forwarding = enable
                # wait for the ARM operation to fully complete (not just be
                # accepted) before re-reading the nic, since the l3fwd test
                # depends on forwarding actually being enabled before it
                # starts sending traffic through this VM.
                network_client.network_interfaces.begin_create_or_update(
                    self._resource_group_name, updated_nic.name, updated_nic
                ).result()
                updated_nic = network_client.network_interfaces.get(
                    self._resource_group_name, nic_name
                )
                assert_that(updated_nic.enable_ip_forwarding).described_as(
                    f"fail to set network interface {nic_name}'s ip forwarding "
                    f"into status [{enable}]"
                ).is_equal_to(enable)

    @retry(HttpResponseError, tries=3, delay=30)  # type: ignore
    def switch_sriov(
        self, enable: bool, wait: bool = True, reset_connections: bool = True
    ) -> None:
        azure_platform: AzurePlatform = self._platform  # type: ignore
        network_client = get_network_client(azure_platform)
        vm = get_vm(azure_platform, self._node)
        status_changed = False
        for nic in vm.network_profile.network_interfaces:
            # get nic name from nic id
            # /subscriptions/[subid]/resourceGroups/[rgname]/providers
            # /Microsoft.Network/networkInterfaces/[nicname]
            nic_name = nic.id.split("/")[-1]
            updated_nic = network_client.network_interfaces.get(
                self._resource_group_name, nic_name
            )
            if updated_nic.enable_accelerated_networking == enable:
                self._log.debug(
                    f"network interface {nic_name}'s accelerated networking default "
                    f"status [{updated_nic.enable_accelerated_networking}] is "
                    f"consistent with set status [{enable}], no need to update."
                )
            else:
                self._log.debug(
                    f"network interface {nic_name}'s accelerated networking default "
                    f"status [{updated_nic.enable_accelerated_networking}], "
                    f"now set its status into [{enable}]."
                )
                updated_nic.enable_accelerated_networking = enable
                network_client.network_interfaces.begin_create_or_update(
                    self._resource_group_name, updated_nic.name, updated_nic
                )
                updated_nic = network_client.network_interfaces.get(
                    self._resource_group_name, nic_name
                )
                assert_that(updated_nic.enable_accelerated_networking).described_as(
                    f"fail to set network interface {nic_name}'s accelerated "
                    f"networking into status [{enable}]"
                ).is_equal_to(enable)
                status_changed = True

        # wait settings effective
        if wait and status_changed:
            self._check_sriov_enabled(enable, reset_connections)

    def is_enabled_sriov(self) -> bool:
        # check whether sriov is enabled on all nics
        azure_platform: AzurePlatform = self._platform  # type: ignore
        network_client = get_network_client(azure_platform)
        sriov_enabled: bool = True
        vm = get_vm(azure_platform, self._node)
        for nic in vm.network_profile.network_interfaces:
            assert_that(nic.id).described_as(
                "Azure NIC reference must include a resource ID"
            ).is_not_none()
            nic_name = nic.id.split("/")[-1]
            nic_info = network_client.network_interfaces.get(
                self._resource_group_name, nic_name
            )
            accelnet_setting = nic_info.enable_accelerated_networking
            # check if all nics have accelnet enabled
            sriov_enabled &= (
                accelnet_setting if isinstance(accelnet_setting, bool) else False
            )
        return sriov_enabled

    @retry(ResourceExistsError, tries=5, delay=2, backoff=1.5)  # type: ignore
    def _update_vm_nics(
        self,
        compute_client: Any,
        resource_group_name: str,
        vm_name: str,
        network_interfaces_section: List[Dict[str, Any]],
    ) -> None:
        """Update VM network interfaces and wait for completion, retrying conflicts."""
        compute_client.virtual_machines.begin_update(
            resource_group_name=resource_group_name,
            vm_name=vm_name,
            parameters={
                "network_profile": {"network_interfaces": network_interfaces_section},
            },
        ).result()

    def attach_nics(
        self, extra_nic_count: int, enable_accelerated_networking: bool = True
    ) -> None:
        if 0 == extra_nic_count:
            return
        azure_platform: AzurePlatform = self._platform  # type: ignore
        network_client = get_network_client(azure_platform)
        compute_client = get_compute_client(azure_platform)
        vm = get_vm(azure_platform, self._node)
        current_nic_count = len(vm.network_profile.network_interfaces)
        nic_count_after_add_extra = extra_nic_count + current_nic_count
        assert (
            self._node.capability.network_interface
            and self._node.capability.network_interface.max_nic_count
        )
        assert isinstance(
            self._node.capability.network_interface.max_nic_count, int
        ), f"actual: {type(self._node.capability.network_interface.max_nic_count)}"
        node_capability_nic_count = (
            self._node.capability.network_interface.max_nic_count
        )
        if nic_count_after_add_extra > node_capability_nic_count:
            raise LisaException(
                f"nic count after add extra nics is {nic_count_after_add_extra},"
                f" it exceeds the vm size's capability {node_capability_nic_count}."
            )
        nic = self._get_primary(vm.network_profile.network_interfaces)
        assert nic.id, "'nic.id' must not be 'None'"
        nic_name = nic.id.split("/")[-1]
        primary_nic = network_client.network_interfaces.get(
            self._resource_group_name, nic_name
        )

        startstop = self._node.features[StartStop]
        startstop.stop()

        network_interfaces_section = []
        index = 0
        while index < current_nic_count + extra_nic_count - 1:
            extra_nic_name = f"{self._node.name}-extra-{index}"
            self._log.debug(f"start to create the nic {extra_nic_name}.")
            params = {
                "location": vm.location,
                "enable_accelerated_networking": enable_accelerated_networking,
                "ip_configurations": [
                    {
                        "name": extra_nic_name,
                        "subnet": {"id": primary_nic.ip_configurations[0].subnet.id},
                        "primary": False,
                    }
                ],
            }
            network_client.network_interfaces.begin_create_or_update(
                resource_group_name=self._resource_group_name,
                network_interface_name=extra_nic_name,
                parameters=params,
            ).result()
            self._log.debug(f"create the nic {extra_nic_name} successfully.")
            extra_nic = network_client.network_interfaces.get(
                network_interface_name=extra_nic_name,
                resource_group_name=self._resource_group_name,
            )

            network_interfaces_section.append({"id": extra_nic.id, "primary": False})
            index += 1
        network_interfaces_section.append({"id": primary_nic.id, "primary": True})

        self._log.debug(f"start to attach the nics into VM {self._node.name}.")
        self._update_vm_nics(
            compute_client,
            self._resource_group_name,
            self._node.name,
            network_interfaces_section,
        )
        self._log.debug(f"attach the nics into VM {self._node.name} successfully.")
        startstop.start()

    def get_nic_count(self, is_sriov_enabled: bool = True) -> int:
        return len(
            [
                x
                for x in self._get_all_nics()
                if x.enable_accelerated_networking == is_sriov_enabled
            ]
        )

    def remove_extra_nics(self) -> None:
        azure_platform: AzurePlatform = self._platform  # type: ignore
        network_client = get_network_client(azure_platform)
        compute_client = get_compute_client(azure_platform)
        vm = get_vm(azure_platform, self._node)
        if len(vm.network_profile.network_interfaces) == 1:
            self._log.debug("No existed extra nics can be disassociated.")
            return
        nic = self._get_primary(vm.network_profile.network_interfaces)
        assert nic.id, "'nic.id' must not be 'None'"
        nic_name = nic.id.split("/")[-1]
        primary_nic = network_client.network_interfaces.get(
            self._resource_group_name, nic_name
        )
        network_interfaces_section = []
        network_interfaces_section.append({"id": primary_nic.id, "primary": True})
        startstop = self._node.features[StartStop]
        startstop.stop()
        self._update_vm_nics(
            compute_client,
            self._resource_group_name,
            self._node.name,
            network_interfaces_section,
        )
        self._log.debug(
            f"Only associated nic {primary_nic.id} into VM {self._node.name}."
        )
        startstop.start()

    def reload_module(self) -> None:
        modprobe_tool = self._node.tools[Modprobe]
        result = modprobe_tool.reload("hv_netvsc")
        rmmod_count = result.get("rmmod_count", 0)
        insmod_count = result.get("insmod_count", 0)
        if not result.get("module_exists") or rmmod_count != 1 or insmod_count != 1:
            raise LisaException(
                "Module hv_netvsc was not reloaded once. "
                f"rmmod count: {rmmod_count}, insmod count: {insmod_count}. "
                f"Reload result: {result}"
            )

    # Subroutine for applying route table to subnet.
    # We don't want to retry the entire routine if we
    # catch an exception in this section.
    @retry(HttpResponseError, tries=5, delay=1, backoff=1.3)  # type: ignore
    def _do_update_subnet(
        self,
        virtual_network_name: str,
        subnet_name: str,
        subnet_mask: str,
        route_table: RouteTable,
    ) -> bool:
        platform: AzurePlatform = self._platform  # type: ignore
        network_client = get_network_client(platform)
        subnet_az = network_client.subnets.get(
            resource_group_name=self._resource_group_name,
            virtual_network_name=virtual_network_name,
            subnet_name=subnet_name,
        )
        # Check the subnet address prefixes to find the desired subnet
        # must handle the case where there is a single address prefix
        # or an array of prefixes. These use distinct property names for some reason
        if subnet_az.address_prefix is not None:
            # single prefix is easy, save for later
            az_subnet = subnet_az.address_prefix
        # otherwise, check the prefixes in the array if it exists.
        elif subnet_az.address_prefix is None and subnet_az.address_prefixes:
            az_subnet = ""
            # check subnet address prefixes if there are more than one
            for subnet in subnet_az.address_prefixes:
                self._log.debug(f"Checking address prefixes: {subnet} == {subnet_mask}")
                if subnet == subnet_mask:
                    az_subnet = subnet
            # if we could not find any, warn and return.
            if not az_subnet:
                self._log.debug(
                    "Warning: could not find subnet to update in vnet "
                    f"{virtual_network_name} skipping updates. "
                    "Checked subnet prefixes: " + " ".join(subnet_az.address_prefixes)
                )
                return False
        # Else, this is a weird situation where a virtual network has no subnets.
        # warn and return. It's unexpected, but we check every vnet in the RG.
        # so it's possible there's just another one that contains the subnet we want.
        # so just warn and return to the higher function to keep checking.
        else:
            self._log.debug(
                "Warning: found a virtual network "
                f"{virtual_network_name}"
                " with no subnets."
            )
            return False
        # finally, apply the routing table if we have a matching subnet
        self._log.debug(f"Checking subnet: {az_subnet} == {subnet_mask}")
        if az_subnet == subnet_mask:
            subnet_az.route_table = route_table
            result = network_client.subnets.begin_create_or_update(
                resource_group_name=self._resource_group_name,
                virtual_network_name=virtual_network_name,
                subnet_name=subnet_name,
                subnet_parameters=subnet_az,
            ).result()
            # log the subnets we're finding along the way...
            self._log.info(
                f'Assigned routing table "{route_table}" to subnet: "{subnet_az}"'
                f' with result: "{result}"'
            )
            return True
        return False

    # Subroutine to create the route table,
    # seperated because the create/apply process has multiple potential timeouts.
    # We don't want to restart the entire process if one step fails.
    @retry(HttpResponseError, tries=5, delay=1, backoff=1.3)  # type: ignore
    def _do_create_route_table(
        self,
        em_first_hop: str,
        subnet_mask: str,
        nic_name: str,
        route_name: str,
        next_hop_type: str,
        dest_hop: str,
    ) -> RouteTable:
        platform: AzurePlatform = self._platform  # type: ignore
        network_client = get_network_client(platform)
        vm = get_vm(platform, self._node)

        # Set up first hop routing rule.
        # If no exact match first hop is provided:
        # assume the rule is to be applied to all traffic on the subnet.
        # Otherwise allow an arbitrary 'first hop' address
        if not em_first_hop:
            address_prefix = subnet_mask
        else:
            address_prefix = em_first_hop

        # NOTE: Next Hop Types
        # 'None' is for dropping all traffic
        # 'VirtualAppliance' is common for sending all traffic on a subnet
        # to a VM (or NetVirtualApplicate aka NVA ) to filter it before forarding.
        # There are other next hop types, see:
        # https://learn.microsoft.com/en-us/azure/virtual-network/virtual-networks-udr-overview#user-defined

        # Step 1: Create the routing table entry, it will be assigned to a subnet later.
        route_table_name = f"{nic_name}-{route_name}-route_table"
        route_table: RouteTable = network_client.route_tables.begin_create_or_update(
            resource_group_name=self._resource_group_name,
            route_table_name=f"{nic_name}-{route_name}-route_table",
            parameters={
                "location": vm.location,
                "properties": {
                    "disableBgpRoutePropagation": False,
                    "routes": [
                        {
                            "name": route_table_name,
                            "properties": {
                                "addressPrefix": address_prefix,
                                "nextHopType": next_hop_type,
                                "nextHopIpAddress": dest_hop,
                            },
                        },
                    ],
                },
            },
        ).result()
        self._log.debug(f"Created routing table:{route_table}")

        return route_table

    @retry(tries=60, delay=10)  # type: ignore
    def _check_sriov_enabled(
        self, enabled: bool, reset_connections: bool = True
    ) -> None:
        if reset_connections:
            self._node.close()
        self._node.nics.check_pci_enabled(enabled)

    def _get_primary(
        self, nics: List[NetworkInterfaceReference]
    ) -> NetworkInterfaceReference:
        for nic in nics:
            if nic.primary:
                return nic

        raise LisaException(f"failed to find primary nic for vm {self._node.name}")

    def _get_all_nics(self) -> Any:
        azure_platform: AzurePlatform = self._platform  # type: ignore
        network_client = get_network_client(azure_platform)
        vm = get_vm(azure_platform, self._node)
        all_nics = []
        for nic in vm.network_profile.network_interfaces:
            # get nic name from nic id
            # /subscriptions/[subid]/resourceGroups/[rgname]/providers
            # /Microsoft.Network/networkInterfaces/[nicname]
            nic_name = nic.id.split("/")[-1]
            all_nics.append(
                network_client.network_interfaces.get(
                    self._resource_group_name, nic_name
                )
            )
        return all_nics

    def get_all_primary_nics_ip_info(self) -> List[IpInfo]:
        interfaces_info_list: List[IpInfo] = []
        for interface in self._get_all_nics():
            interfaces_info_list.append(
                IpInfo(
                    interface.name,
                    ":".join(interface.mac_address.lower().split("-")),
                    [
                        x.private_ip_address
                        for x in interface.ip_configurations
                        if x.primary
                    ][0],
                )
            )
        return interfaces_info_list

    def get_all_nics_ip_info(self) -> List[IpInfo]:
        interfaces_info_list: List[IpInfo] = []
        for interface in self._get_all_nics():
            interfaces_info_list.append(
                IpInfo(
                    interface.name,
                    ":".join(interface.mac_address.lower().split("-")),
                    [x.private_ip_address for x in interface.ip_configurations][0],
                )
            )
        return interfaces_info_list


# Tuple: (Disk Size, IOPS, Throughput)
_disk_size_performance_map: Dict[schema.DiskType, List[Tuple[int, int, int]]] = {
    schema.DiskType.PremiumSSDLRS: [
        (4, 120, 25),
        (64, 240, 50),
        (128, 500, 100),
        (256, 1100, 125),
        (512, 2300, 150),
        (1024, 5000, 200),
        (2048, 7500, 250),
        (8192, 16000, 500),
        (16384, 18000, 750),
        (32767, 20000, 900),
    ],
    # Maximum settings per size: 500 IOPS per GiB (at least 3000, at most 80000), and
    # 0.25 MB/s per IOPS (at most 2000). Azure rejects anything higher.
    # https://learn.microsoft.com/en-us/azure/virtual-machines/disks-types#premium-ssd-v2-performance # noqa: E501
    schema.DiskType.PremiumV2SSDLRS: [
        (4, 3000, 750),
        (8, 4000, 1000),
        (16, 8000, 2000),
        (32, 16000, 2000),
        (64, 32000, 2000),
        (128, 64000, 2000),
        (160, 80000, 2000),
        (256, 80000, 2000),
        (512, 80000, 2000),
        (1024, 80000, 2000),
    ],
    schema.DiskType.StandardHDDLRS: [
        (32, 500, 60),
        (8192, 1300, 300),
        (16384, 2000, 500),
    ],
    schema.DiskType.StandardSSDLRS: [
        (4, 500, 60),
        (8192, 2000, 400),
        (16384, 4000, 600),
        (32767, 6000, 750),
    ],
    schema.DiskType.UltraSSDLRS: [
        (4, 1200, 300),
        (8, 2400, 600),
        (16, 4800, 1200),
        (32, 9600, 2400),
        (64, 19200, 4000),
        (128, 38400, 4000),
        (256, 76800, 4000),
        (512, 153600, 4000),
        (1024, 160000, 4000),
    ],
}


@dataclass_json()
@dataclass()
class AzureDiskOptionSettings(schema.DiskOptionSettings):
    has_resource_disk: Optional[bool] = None
    ephemeral_disk_placement_type: Optional[
        Union[search_space.SetSpace[DiskPlacementType], DiskPlacementType]
    ] = field(  # type: ignore
        default_factory=partial(
            search_space.SetSpace,
            items=[
                DiskPlacementType.NONE,
                DiskPlacementType.RESOURCE,
                DiskPlacementType.CACHE,
                DiskPlacementType.NVME,
            ],
        ),
        metadata=field_metadata(
            decoder=partial(
                search_space.decode_nullable_set_space,
                base_type=DiskPlacementType,
                default_values=[
                    DiskPlacementType.NONE,
                    DiskPlacementType.RESOURCE,
                    DiskPlacementType.CACHE,
                    DiskPlacementType.NVME,
                ],
            )
        ),
    )

    def __hash__(self) -> int:
        return super().__hash__()

    def __str__(self) -> str:
        return self.__repr__()

    def __repr__(self) -> str:
        return (
            f"has_resource_disk: {self.has_resource_disk},"
            f"ephemeral_disk_placement_type: {self.ephemeral_disk_placement_type},"
            f"{super().__repr__()}"
        )

    def __eq__(self, o: object) -> bool:
        if not super().__eq__(o):
            return False

        assert isinstance(o, AzureDiskOptionSettings), f"actual: {type(o)}"
        return self.has_resource_disk == o.has_resource_disk and super().__eq__(o)

    # It uses to override requirement operations.
    def check(self, capability: Any) -> search_space.ResultReason:
        assert isinstance(
            capability, AzureDiskOptionSettings
        ), f"actual: {type(capability)}"
        result = super().check(capability)

        result.merge(
            search_space.check_setspace(self.os_disk_type, capability.os_disk_type),
            "os_disk_type",
        )
        result.merge(
            search_space.check_countspace(self.os_disk_size, capability.os_disk_size),
            "os_disk_size",
        )
        result.merge(
            search_space.check_setspace(self.data_disk_type, capability.data_disk_type),
            "disk_type",
        )
        result.merge(
            search_space.check_countspace(
                self.data_disk_count, capability.data_disk_count
            ),
            "data_disk_count",
        )
        result.merge(
            search_space.check_countspace(
                self.data_disk_iops, capability.data_disk_iops
            ),
            "data_disk_iops",
        )
        result.merge(
            search_space.check_countspace(
                self.data_disk_throughput, capability.data_disk_throughput
            ),
            "data_disk_throughput",
        )
        result.merge(
            search_space.check_countspace(
                self.data_disk_size, capability.data_disk_size
            ),
            "data_disk_size",
        )
        result.merge(
            self._check_has_resource_disk(
                self.has_resource_disk, capability.has_resource_disk
            ),
            "has_resource_disk",
        )
        result.merge(
            search_space.check_setspace(
                self.ephemeral_disk_placement_type,
                capability.ephemeral_disk_placement_type,
            ),
            "ephemeral_disk_placement_type",
        )
        result.merge(
            search_space.check_countspace(
                self.max_data_disk_count, capability.max_data_disk_count
            ),
            "max_data_disk_count",
        )
        result.merge(
            search_space.check_setspace(
                self.disk_controller_type, capability.disk_controller_type
            ),
            "disk_controller_type",
        )

        return result

    def _call_requirement_method(  # noqa: C901
        self, method: RequirementMethod, capability: Any
    ) -> Any:
        assert isinstance(
            capability, AzureDiskOptionSettings
        ), f"actual: {type(capability)}"

        assert (
            capability.os_disk_type
        ), "capability should have at least one OS disk type, but it's None"
        assert (
            capability.data_disk_type
        ), "capability should have at least one disk type, but it's None"
        assert (
            capability.disk_controller_type
        ), "capability should have at least one disk controller type, but it's None"
        value = AzureDiskOptionSettings()
        super_value = schema.DiskOptionSettings._call_requirement_method(
            self, method, capability
        )
        set_filtered_fields(super_value, value, ["data_disk_count"])

        cap_os_disk_type = capability.os_disk_type
        if isinstance(cap_os_disk_type, search_space.SetSpace):
            assert (
                len(cap_os_disk_type) > 0
            ), "capability should have at least one disk type, but it's empty"
        elif isinstance(cap_os_disk_type, schema.DiskType):
            cap_os_disk_type = search_space.SetSpace[schema.DiskType](
                is_allow_set=True, items=[cap_os_disk_type]
            )
        else:
            raise LisaException(
                f"unknown OS disk type on capability, type: {cap_os_disk_type}"
            )

        value.os_disk_type = getattr(
            search_space, f"{method.value}_setspace_by_priority"
        )(self.os_disk_type, capability.os_disk_type, schema.disk_type_priority)

        cap_disk_type = capability.data_disk_type
        if isinstance(cap_disk_type, search_space.SetSpace):
            assert (
                len(cap_disk_type) > 0
            ), "capability should have at least one disk type, but it's empty"
        elif isinstance(cap_disk_type, schema.DiskType):
            cap_disk_type = search_space.SetSpace[schema.DiskType](
                is_allow_set=True, items=[cap_disk_type]
            )
        else:
            raise LisaException(
                f"unknown disk type on capability, type: {cap_disk_type}"
            )

        if self.os_disk_size is not None or capability.os_disk_size is not None:
            value.os_disk_size = getattr(search_space, f"{method.value}_countspace")(
                self.os_disk_size, capability.os_disk_size
            )

        value.data_disk_type = getattr(
            search_space, f"{method.value}_setspace_by_priority"
        )(self.data_disk_type, capability.data_disk_type, schema.disk_type_priority)

        cap_disk_controller_type = capability.disk_controller_type
        if isinstance(cap_disk_controller_type, search_space.SetSpace):
            assert len(cap_disk_controller_type) > 0, (
                "capability should have at least one "
                "disk controller type, but it's empty"
            )
        elif isinstance(cap_disk_controller_type, schema.DiskControllerType):
            cap_disk_controller_type = search_space.SetSpace[schema.DiskControllerType](
                is_allow_set=True, items=[cap_disk_controller_type]
            )
        else:
            raise LisaException(
                "unknown disk controller type "
                f"on capability, type: {cap_disk_controller_type}"
            )

        value.disk_controller_type = getattr(
            search_space, f"{method.value}_setspace_by_priority"
        )(
            self.disk_controller_type,
            capability.disk_controller_type,
            schema.disk_controller_type_priority,
        )

        # refer
        # https://learn.microsoft.com/en-us/powershell/module/az.compute/set-azvmssstorageprofile?view=azps-13.0.0             # noqa: E501
        # https://github.com/MicrosoftDocs/azure-compute-docs/blob/main/articles/virtual-machines/ephemeral-os-disks-faq.md    # noqa: E501
        # Currently, the supported ephemeral disk placement types are - Resource(or Temp), Cache and NVMe.                     # noqa: E501
        # The Ephemeral Disk Placement type is set in the "DiffDiskPlacement" property of the VM's storage profile.            # noqa: E501
        if value.os_disk_type == schema.DiskType.Ephemeral:
            cap_ephemeral_disk_placement_type = capability.ephemeral_disk_placement_type
            if isinstance(cap_ephemeral_disk_placement_type, search_space.SetSpace):
                assert len(cap_ephemeral_disk_placement_type) > 0, (
                    "capability should have at least one ephemeral disk placement type,"
                    " but it's empty"
                )
            elif isinstance(cap_ephemeral_disk_placement_type, DiskPlacementType):
                cap_ephemeral_disk_placement_type = search_space.SetSpace[
                    DiskPlacementType
                ](is_allow_set=True, items=[cap_ephemeral_disk_placement_type])
            else:
                raise LisaException(
                    "unknown ephemeral disk placement type "
                    f"on capability, type: {cap_ephemeral_disk_placement_type}"
                )

            value.ephemeral_disk_placement_type = getattr(
                search_space, f"{method.value}_setspace_by_priority"
            )(
                self.ephemeral_disk_placement_type,
                capability.ephemeral_disk_placement_type,
                get_disk_placement_priority(),
            )
        else:
            value.ephemeral_disk_placement_type = DiskPlacementType.NONE

        # below values affect data disk only.
        if self.data_disk_count is not None or capability.data_disk_count is not None:
            value.data_disk_count = getattr(search_space, f"{method.value}_countspace")(
                self.data_disk_count, capability.data_disk_count
            )

        if (
            self.max_data_disk_count is not None
            or capability.max_data_disk_count is not None
        ):
            value.max_data_disk_count = getattr(
                search_space, f"{method.value}_countspace"
            )(self.max_data_disk_count, capability.max_data_disk_count)

        # The Ephemeral doesn't support data disk, but it needs a value. And it
        # doesn't need to calculate on intersect
        value.data_disk_iops = 0
        value.data_disk_throughput = 0
        value.data_disk_size = 0

        if method == RequirementMethod.choose_value:
            assert isinstance(
                value.data_disk_type, schema.DiskType
            ), f"actual: {type(value.data_disk_type)}"
            disk_type_performance = _disk_size_performance_map.get(
                value.data_disk_type, None
            )
            # ignore unsupported disk type like Ephemeral. It supports only os
            # disk. Calculate for iops, if it has value. If not, try disk size
            if disk_type_performance:
                req_disk_iops = search_space.count_space_to_int_range(
                    self.data_disk_iops
                )
                cap_disk_iops = search_space.count_space_to_int_range(
                    capability.data_disk_iops
                )
                min_iops = max(req_disk_iops.min, cap_disk_iops.min)
                max_iops = min(req_disk_iops.max, cap_disk_iops.max)

                req_disk_throughput = search_space.count_space_to_int_range(
                    self.data_disk_throughput
                )
                cap_disk_throughput = search_space.count_space_to_int_range(
                    capability.data_disk_throughput
                )
                min_throughput = max(req_disk_throughput.min, cap_disk_throughput.min)
                max_throughput = min(req_disk_throughput.max, cap_disk_throughput.max)

                req_disk_size = search_space.count_space_to_int_range(
                    self.data_disk_size
                )
                cap_disk_size = search_space.count_space_to_int_range(
                    capability.data_disk_size
                )
                min_size = max(req_disk_size.min, cap_disk_size.min)
                max_size = min(req_disk_size.max, cap_disk_size.max)

                compliant_sizes = [
                    size
                    for size, iops, throughput in disk_type_performance
                    if iops >= min_iops
                    and iops <= max_iops
                    and throughput >= min_throughput
                    and throughput <= max_throughput
                    and size >= min_size
                    and size <= max_size
                ]
                if not compliant_sizes:
                    raise NotMeetRequirementException(
                        f"DiskType {value.data_disk_type} cannot "
                        "achieve the requirement: "
                        f"{min_iops} <= IOPS <= {max_iops}, "
                        f"{min_throughput} <= Throughput <= {max_throughput}, "
                        f"{min_size} <= Disk Size <= {max_size}. "
                        "Consider specifiying a different disk type, "
                        "or changing your requirements."
                    )
                value.data_disk_size = min(compliant_sizes)

                (
                    value.data_disk_iops,
                    value.data_disk_throughput,
                ) = self._get_disk_performance_from_size(
                    value.data_disk_size, disk_type_performance
                )

        elif method == RequirementMethod.intersect:
            value.data_disk_iops = search_space.intersect_countspace(
                self.data_disk_iops, capability.data_disk_iops
            )
            value.data_disk_throughput = search_space.intersect_countspace(
                self.data_disk_throughput, capability.data_disk_throughput
            )
            value.data_disk_size = search_space.intersect_countspace(
                self.data_disk_size, capability.data_disk_size
            )

        # all caching types are supported, so just take the value from requirement.
        value.data_disk_caching_type = self.data_disk_caching_type

        check_result = self._check_has_resource_disk(
            self.has_resource_disk, capability.has_resource_disk
        )
        if not check_result.result:
            raise NotMeetRequirementException("capability doesn't support requirement")
        value.has_resource_disk = capability.has_resource_disk

        return value

    def _get_disk_performance_from_size(
        self, data_disk_size: int, disk_type_performance: List[Tuple[int, int, int]]
    ) -> Tuple[int, int]:
        return next(
            (iops, throughput)
            for size, iops, throughput in disk_type_performance
            if size == data_disk_size
        )

    def _check_has_resource_disk(
        self, requirement: Optional[bool], capability: Optional[bool]
    ) -> search_space.ResultReason:
        result = search_space.ResultReason()
        # if requirement is none, capability can be either of True or False
        # else requirement should match capability
        if requirement is not None:
            if capability is None:
                result.add_reason(
                    "if requirements isn't None, capability shouldn't be None"
                )
            else:
                if requirement != capability:
                    result.add_reason(
                        "requirement is a truth value, capability should be exact "
                        f"match, requirement: {requirement}, "
                        f"capability: {capability}"
                    )

        return result

    def _get_key(self) -> str:
        return f"{super()._get_key()}/{self.has_resource_disk}"


class Disk(AzureFeatureMixin, features.Disk):
    """
    This Disk feature is mainly to associate Azure disk options settings.
    """

    # /dev/disk/azure/scsi1/lun0
    # /dev/disk/azure/scsi1/lun63
    SCSI_PATTERN = re.compile(r"/dev/disk/azure/scsi[0-9]/lun[0-9][0-9]?$", re.M)
    UN_SUPPORT_SETTLE = re.compile(r"trigger: unrecognized option '--settle'", re.M)

    # /sys/block/sda = > sda
    # /sys/block/sdb = > sdb
    DISK_LABEL_PATTERN = re.compile(r"/sys/block/(?P<label>sd\w*)", re.M)

    # =>       40  369098672  da1  GPT  (176G)
    DISK_LABEL_PATTERN_BSD = re.compile(
        r"^=>\s+\d+\s+\d+\s+(?P<label>\w*)\s+\w+\s+\(\w+\)", re.M
    )

    # mounts:
    #   - [ ephemeral0, /mnt/resource ]
    EPHEMERAL_DISK_PATTERN = re.compile(
        r"^(?!\s*#)\s*mounts:\s+-\s*\[\s*ephemeral[0-9]+,\s*([^,\s]+)\s*\]", re.M
    )

    # <Msft Virtual Disk 1.0>            at scbus0 target 0 lun 0 (pass0,da0)
    # <Msft Virtual Disk 1.0>            at scbus0 target 0 lun 1 (pass1,da1)
    # <Msft Virtual DVD-ROM 1.0>         at scbus0 target 0 lun 2 (pass2,cd0)
    # <Msft Virtual Disk 1.0>            at scbus1 target 0 lun 0 (da6,pass7)
    # <Msft Virtual Disk 1.0>            at scbus1 target 0 lun 1 (da9,pass10)
    # <Msft Virtual Disk 1.0>            at scbus1 target 0 lun 2 (da7,pass8)
    # <Msft Virtual Disk 1.0>            at scbus1 target 0 lun 3 (da8,pass9)
    # <Msft Virtual Disk 1.0>            at scbus1 target 0 lun 4 (da5,pass6)
    # <Msft Virtual Disk 1.0>            at scbus1 target 0 lun 6 (da4,pass5)
    # <Msft Virtual Disk 1.0>            at scbus1 target 0 lun 7 (da3,pass4)
    LUN_PATTERN_BSD = re.compile(
        r"at\s+scbus\d+\s+target\s+\d+\s+lun\s+(\d+)\s+\(.*(da\d+)", re.M
    )
    _resource_disk_type: Optional[schema.ResourceDiskType] = None

    @classmethod
    def settings_type(cls) -> Type[schema.FeatureSettings]:
        return AzureDiskOptionSettings

    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        super()._initialize(*args, **kwargs)
        self._initialize_information(self._node)
        self._get_vm_with_disk_state()

    def get_hardware_disk_controller_type(self) -> Any:
        azure_platform: AzurePlatform = self._platform  # type: ignore
        vm = get_vm(azure_platform, self._node)
        return vm.storage_profile.disk_controller_type

    def _get_scsi_data_disks(self) -> List[str]:
        # This method restuns azure data disks attached to you given VM.
        # refer here to get data disks from folder /dev/disk/azure/scsi1
        # Example: /dev/disk/azure/scsi1/lun0
        # https://docs.microsoft.com/en-us/troubleshoot/azure/virtual-machines/troubleshoot-device-names-problems#identify-disk-luns  # noqa: E501
        ls_tools = self._node.tools[Ls]
        files = ls_tools.list("/dev/disk/azure/scsi1", sudo=True)

        azure_scsi_disks = []
        assert self._node.capability.disk
        assert isinstance(self._node.capability.disk.max_data_disk_count, int)
        if len(files) == 0 and self._node.capability.disk.data_disk_count != 0:
            os = self._node.os
            # https://docs.microsoft.com/en-us/troubleshoot/azure/virtual-machines/troubleshoot-device-names-problems#get-the-latest-azure-storage-rules  # noqa: E501
            # there are known issues on ubuntu 16.04, rhel 9.0 and mariner 3.0
            # try to workaround it
            if (
                (isinstance(os, Ubuntu) and os.information.release <= "16.04")
                or (isinstance(os, Redhat) and os.information.release >= "9.0")
                or isinstance(os, CBLMariner)
            ):
                self._log.debug(
                    "download udev rules to construct a set of "
                    "symbolic links under the /dev/disk/azure path"
                )
                if ls_tools.is_file(
                    self._node.get_pure_path("/dev/disk/azure"), sudo=True
                ):
                    self._node.tools[Rm].remove_file("/dev/disk/azure", sudo=True)
                self._node.tools[Curl].fetch(
                    arg="-o /etc/udev/rules.d/66-azure-storage.rules",
                    execute_arg="",
                    url="https://raw.githubusercontent.com/Azure/WALinuxAgent/master/config/66-azure-storage.rules",  # noqa: E501
                    sudo=True,
                    cwd=self._node.get_pure_path("/etc/udev/rules.d/"),
                )
                cmd_result = self._node.execute(
                    "udevadm trigger --settle --subsystem-match=block", sudo=True
                )
                if get_matched_str(cmd_result.stdout, self.UN_SUPPORT_SETTLE):
                    self._node.execute(
                        "udevadm trigger --subsystem-match=block", sudo=True
                    )
                check_till_timeout(
                    lambda: len(ls_tools.list("/dev/disk/azure/scsi1", sudo=True)) > 0,
                    timeout_message="wait for dev rule take effect",
                )
                files = ls_tools.list("/dev/disk/azure/scsi1", sudo=True)
        azure_scsi_disks = [
            x for x in files if get_matched_str(x, self.SCSI_PATTERN) != ""
        ]
        return azure_scsi_disks

    def get_luns(self) -> Dict[str, int]:
        # get azure scsi attached disks
        device_luns = {}
        # If disk_controller_type == NVME
        #
        # LUN numbers is a concept of SCSI and not applicable for NVME.
        # But in Azure, remote data disks attached with NVME disk controller show LUN
        # numbers in "Namespace" field of nvme-cli output with an off set of +2.
        # If we reduce the Namespace id by 2 we can get the LUN id of any attached
        # azure data disks.
        # Example:
        # root@lisa--170-e0-n0:/home/lisa# nvme -list
        # Node                  SN                   Model                                    Namespace Usage                      Format           FW Rev   # noqa: E501
        # --------------------- -------------------- ---------------------------------------- --------- -------------------------- ---------------- -------  # noqa: E501
        # /dev/nvme0n1          SN: 000001           MSFT NVMe Accelerator v1.0               1          29.87  GB /  29.87  GB    512   B +  0 B   v1.0000  # noqa: E501
        # /dev/nvme0n2          SN: 000001           MSFT NVMe Accelerator v1.0               2           4.29  GB /   4.29  GB    512   B +  0 B   v1.0000  # noqa: E501
        # /dev/nvme0n3          SN: 000001           MSFT NVMe Accelerator v1.0               15         44.02  GB /  44.02  GB    512   B +  0 B   v1.0000  # noqa: E501
        # /dev/nvme0n4          SN: 000001           MSFT NVMe Accelerator v1.0               14          6.44  GB /   6.44  GB    512   B +  0 B   v1.0000  # noqa: E501
        # /dev/nvme1n1          68e8d42a7ed4e5f90002 Microsoft NVMe Direct Disk v2            1         472.45  GB / 472.45  GB    512   B +  0 B   NVMDV00  # noqa: E501
        # /dev/nvme2n1          68e8d42a7ed4e5f90001 Microsoft NVMe Direct Disk v2            1         472.45  GB / 472.45  GB    512   B +  0 B   NVMDV00  # noqa: E501
        #
        # In the above output all devices starting with /dev/nvme0 are
        # Azure remote data disks.
        # /dev/nvme0n1 is the OS disk and
        # /dev/nvme0n2, /dev/nvme0n3, /dev/nvme0n4 are azure remote data disks.
        # They are connected at LUN 0, 13 and 12 respectively and their Namespace ids
        # are 2, 15 and 14.
        node_disk = self._node.features[Disk]
        if node_disk.get_os_disk_controller_type() == schema.DiskControllerType.NVME:
            data_disks = self.get_raw_data_disks()
            nvme_device_ids = self._node.tools[Nvmecli].get_namespace_ids(
                force_run=True
            )

            for nvme_device_id in nvme_device_ids:
                nvme_device_file = list(nvme_device_id.keys())[0]
                if self._is_remote_data_disk(nvme_device_file):
                    # Reduce 2 from Namespace to get the actual LUN number.
                    device_lun = int(list(nvme_device_id.values())[0]) - 2
                    if nvme_device_file in data_disks:
                        device_luns.update(
                            {
                                nvme_device_file: device_lun,
                            }
                        )
            return device_luns
        # If disk_controller_type == SCSI
        elif node_disk.get_os_disk_controller_type() == schema.DiskControllerType.SCSI:
            if isinstance(self._node.os, BSD):
                cmd_result = self._node.execute(
                    "camcontrol devlist",
                    shell=True,
                    sudo=True,
                )
                for line in cmd_result.stdout.splitlines():
                    match = self.LUN_PATTERN_BSD.search(line)
                    if match:
                        lun_number = int(match.group(1))
                        device_name = match.group(2)
                        device_luns.update({device_name: lun_number})
            else:
                azure_scsi_disks = self._get_scsi_data_disks()
                device_luns = {}
                lun_number_pattern = re.compile(r"[0-9]+$", re.M)
                for disk in azure_scsi_disks:
                    # /dev/disk/azure/scsi1/lun20 -> 20
                    device_lun = int(get_matched_str(disk, lun_number_pattern))
                    # readlink -f /dev/disk/azure/scsi1/lun0
                    # /dev/sdc
                    cmd_result = self._node.execute(
                        f"readlink -f {disk}", shell=True, sudo=True
                    )
                    device_luns.update({cmd_result.stdout: device_lun})
        return device_luns

    def get_raw_data_disks(self) -> List[str]:
        # Handle BSD case
        if isinstance(self._node.os, BSD):
            return self._get_raw_data_disks_bsd()

        # disk_controller_type == NVME
        node_disk = self._node.features[Disk]
        if node_disk.get_os_disk_controller_type() == schema.DiskControllerType.NVME:
            # With NVMe disk controller type, all remote SCSI disks are connected to
            # same NVMe controller. The same controller is used by OS disk.
            # This loop collects all the SCSI remote disks except OS disk.
            nvme_cli = self._node.tools[Nvmecli]
            nvme_disks = nvme_cli.get_disks(force_run=True)
            disk_array = []
            for nvme_disk in nvme_disks:
                if self._is_remote_data_disk(nvme_disk):
                    disk_array.append(nvme_disk)
            return disk_array

        # disk_controller_type == SCSI

        # get azure scsi attached disks
        azure_scsi_disks = self._get_scsi_data_disks()
        assert_that(len(azure_scsi_disks)).described_as(
            "no data disks info found under /dev/disk/azure/scsi1"
        ).is_greater_than(0)
        assert azure_scsi_disks, "not find data disks"
        disk_array = [""] * len(azure_scsi_disks)
        for disk in azure_scsi_disks:
            # readlink -f /dev/disk/azure/scsi1/lun0
            # /dev/sdc
            cmd_result = self._node.execute(
                f"readlink -f {disk}", shell=True, sudo=True
            )
            disk_array[
                int(disk.split("/")[-1].replace("lun", ""))
            ] = cmd_result.stdout.strip()
        return disk_array

    def get_all_disks(self) -> List[str]:
        if isinstance(self._node.os, BSD):
            disk_label_pattern = self.DISK_LABEL_PATTERN_BSD
            cmd_result = self._node.execute("gpart show", shell=True, sudo=True)
        else:
            disk_label_pattern = self.DISK_LABEL_PATTERN
            cmd_result = self._node.execute(
                "ls -d /sys/block/sd*", shell=True, sudo=True
            )
        matched = find_patterns_in_lines(cmd_result.stdout, [disk_label_pattern])
        assert matched[0], "not found the matched disk label"
        return list(set(matched[0]))

    @retry(ResourceExistsError, tries=5, delay=2, backoff=1.5)  # type: ignore
    def _update_vm_disks(
        self,
        compute_client: Any,
        resource_group_name: str,
        vm_name: str,
        vm: Any,
    ) -> None:
        """Helper method to update the VM's attached disks with retry logic.

        Attaching/detaching a data disk is a read-modify-write of the whole
        VM resource. A concurrent write to the same VM landing in that
        window (another disk operation, an extension status update, etc.)
        makes ARM reject this call with ResourceExistsError
        (ConflictingConcurrentWriteNotAllowed). Retry, mirroring
        NetworkInterface._update_vm_nics/Resize._update_vm_size.
        """
        async_vm_update = compute_client.virtual_machines.begin_create_or_update(
            resource_group_name,
            vm_name,
            vm,
        )
        async_vm_update.wait()

    def _get_vm_with_disk_state(self) -> Any:
        azure_platform: AzurePlatform = self._platform  # type: ignore
        vm = get_vm(azure_platform, self._node)
        if vm.storage_profile.data_disks is None:
            vm.storage_profile.data_disks = []
        assert self._node.capability.disk
        self._node.capability.disk.data_disk_count = len(vm.storage_profile.data_disks)
        return vm

    def check_data_disk_performance(self) -> None:
        assert self._node.capability.disk
        expected_iops = search_space.count_space_to_int_range(
            self._node.capability.disk.data_disk_iops
        ).min
        expected_throughput = search_space.count_space_to_int_range(
            self._node.capability.disk.data_disk_throughput
        ).min

        platform: AzurePlatform = self._platform  # type: ignore
        vm = self._get_vm_with_disk_state()
        managed_disks = {
            disk.name: disk
            for disk in get_compute_client(platform).disks.list_by_resource_group(
                self._resource_group_name
            )
        }
        for data_disk in vm.storage_profile.data_disks:
            managed_disk = managed_disks.get(data_disk.name)
            if managed_disk is None:
                raise LisaException(
                    f"Cannot find data disk {data_disk.name} in resource group "
                    f"{self._resource_group_name} to check its performance settings."
                )
            iops = managed_disk.disk_iops_read_write or 0
            throughput = managed_disk.disk_m_bps_read_write or 0
            self._log.debug(
                f"data disk {data_disk.name} is provisioned with {iops} IOPS, "
                f"{throughput} MB/s"
            )
            if iops < expected_iops or throughput < expected_throughput:
                raise LisaException(
                    f"Data disk {data_disk.name} is provisioned with {iops} IOPS and "
                    f"{throughput} MB/s, but {expected_iops} IOPS and "
                    f"{expected_throughput} MB/s are expected. Performance results "
                    "would be limited by the disk settings."
                )

    def add_data_disk(
        self,
        count: int,
        disk_type: schema.DiskType = schema.DiskType.StandardHDDLRS,
        size_in_gb: int = 20,
        lun: int = -1,
    ) -> List[str]:
        assert_that(
            count, "Data disk add count must not be negative"
        ).is_greater_than_or_equal_to(0)
        if lun != -1:
            assert_that(
                count,
                "Data disk add count should be equal to 1"
                " when 'lun' number is passed by the caller",
            ).is_equal_to(1)
        disk_sku = _disk_type_mapping.get(disk_type, None)
        assert disk_sku
        assert self._node.capability.disk
        assert isinstance(self._node.capability.disk.max_data_disk_count, int)
        platform: AzurePlatform = self._platform  # type: ignore
        compute_client = get_compute_client(platform)
        node_context = self._node.capability.get_extended_runbook(AzureNodeSchema)
        vm = self._get_vm_with_disk_state()
        data_disks = vm.storage_profile.data_disks
        occupied_luns = {disk.lun for disk in data_disks}
        max_disk_count = self._node.capability.disk.max_data_disk_count
        if count > max_disk_count - len(data_disks):
            raise LisaException(
                f"Cannot add {count} data disks: {len(data_disks)} of "
                f"{max_disk_count} disks are already attached to {vm.name}"
            )
        if lun != -1:
            if lun in occupied_luns:
                raise LisaException(f"LUN {lun} is already occupied on {vm.name}")
            luns = [lun]
        else:
            luns = [
                value for value in range(max_disk_count) if value not in occupied_luns
            ][:count]
        existing_names = {
            disk.name
            for disk in compute_client.disks.list_by_resource_group(
                self._resource_group_name
            )
        }
        existing_names.update(disk.name for disk in data_disks)
        existing_names.update(self.disks)

        # create managed disk
        managed_disks = []
        disk_index = len(data_disks)
        for _ in luns:
            name = f"lisa_data_disk_{disk_index}_{self._node.name}"
            while name in existing_names:
                disk_index += 1
                name = f"lisa_data_disk_{disk_index}_{self._node.name}"
            existing_names.add(name)
            # Keep failed or timed-out creations visible to after_case cleanup.
            self.disks.append(name)
            async_disk_update = compute_client.disks.begin_create_or_update(
                self._resource_group_name,
                name,
                {
                    "location": node_context.location,
                    "disk_size_gb": size_in_gb,
                    "sku": {"name": disk_sku},
                    "creation_data": {"create_option": DiskCreateOption.empty},
                },
            )
            managed_disks.append(async_disk_update.result())

        # attach managed disk
        for lun_temp, managed_disk in zip(luns, managed_disks):
            self._log.debug(f"attaching disk {managed_disk.name} at lun #{lun_temp}")
            vm.storage_profile.data_disks.append(
                {
                    "lun": lun_temp,
                    "name": managed_disk.name,
                    "create_option": DiskCreateOptionTypes.attach,
                    "managed_disk": {"id": managed_disk.id},
                }
            )

        # update vm
        self._update_vm_disks(compute_client, self._resource_group_name, vm.name, vm)

        # update data disk count
        add_disk_names = [managed_disk.name for managed_disk in managed_disks]
        self._node.capability.disk.data_disk_count = len(vm.storage_profile.data_disks)

        return add_disk_names

    def remove_data_disk(self, names: Optional[List[str]] = None) -> None:
        assert self._node.capability.disk
        platform: AzurePlatform = self._platform  # type: ignore
        compute_client = get_compute_client(platform)
        vm = self._get_vm_with_disk_state()

        if names is None:
            # Recover this VM's hot-add disks after in-memory tracking is lost.
            disk_name_pattern = re.compile(
                rf"lisa_data_disk_\d+_{re.escape(self._node.name)}"
            )
            recovered_names = [
                disk.name
                for disk in vm.storage_profile.data_disks
                if disk_name_pattern.fullmatch(disk.name)
            ]
            recovered_names += [
                disk.name
                for disk in compute_client.disks.list_by_resource_group(
                    self._resource_group_name
                )
                if disk_name_pattern.fullmatch(disk.name)
                and (not disk.managed_by or disk.managed_by.lower() == vm.id.lower())
            ]
            names = self.disks + recovered_names
        names = list(dict.fromkeys(names))

        # remove managed disk
        data_disks = vm.storage_profile.data_disks
        remaining_disks = [disk for disk in data_disks if disk.name not in names]

        # update vm
        if len(remaining_disks) != len(data_disks):
            vm.storage_profile.data_disks = remaining_disks
            self._update_vm_disks(
                compute_client, self._resource_group_name, vm.name, vm
            )
        self._node.capability.disk.data_disk_count = len(remaining_disks)

        # delete managed disk
        for name in names:
            try:
                async_disk_delete = compute_client.disks.begin_delete(
                    self._resource_group_name, name
                )
                async_disk_delete.wait()
            except ResourceNotFoundError:
                self._log.debug(f"Managed disk {name} is already absent")
            self.disks = [disk_name for disk_name in self.disks if disk_name != name]

        self._node.close()

    # verify that resource disk is mounted
    # function returns successfully if disk matching mount point is present.
    # raises exception if the resource disk is not mounted
    # in Azure only SCSI disks are mounted but not NVMe disks
    def check_resource_disk_mounted(self) -> bool:
        resource_disk_mount_point = self.get_resource_disk_mount_point()
        resourcedisk = self.get_partition_with_mount_point(resource_disk_mount_point)
        if not resourcedisk:
            raise LisaException(
                f"Resource disk is not mounted at {resource_disk_mount_point}"
            )
        return True

    # get resource disk type
    # function returns the type of resource disk/disks available on the VM
    # raises exception if no resource disk is available
    def get_resource_disk_type(self) -> schema.ResourceDiskType:
        if self._resource_disk_type is None:
            resource_disks = self.get_resource_disks()
            if not resource_disks:
                raise LisaException("No Resource disks are available on VM")
            self._resource_disk_type = schema.ResourceDiskType(
                self._node.features[Disk].get_disk_type(disk=resource_disks[0])
            )
        return self._resource_disk_type

    def get_resource_disks(self) -> List[str]:
        resource_disk_list = []
        resource_disk_mount_point = self.get_resource_disk_mount_point()
        resourcedisk = self._node.features[Disk].get_partition_with_mount_point(
            resource_disk_mount_point
        )
        if resourcedisk:
            resource_disk_list = [resourcedisk.name]
        else:
            resource_disk_list = self._node.features[Nvme].get_raw_nvme_disks()
        return resource_disk_list

    def get_resource_disk_mount_point(self) -> str:
        # get customize mount point from cloud-init configuration file from /etc/cloud/
        # if not found, use default mount point /mnt for cloud-init
        if is_cloud_init_enabled(self._node):
            self._log.debug("Disk handled by cloud-init.")
            # get mount point from cloud-init config files
            find_tool = self._node.tools[Find]
            file_list = find_tool.find_files(
                self._node.get_pure_path("/etc/cloud/"),
                "*.cfg",
                sudo=True,
                ignore_not_exist=True,
                file_type="f",
            )
            conf_content = ""
            for found_file in file_list:
                conf_content = conf_content + self._node.tools[Cat].read(
                    str(found_file), sudo=True, no_debug_log=True
                )
            match = self.EPHEMERAL_DISK_PATTERN.search(conf_content)

            if match:
                mount_point = match.group(1)
                self._log.debug(
                    f"Found mount point {mount_point} from "
                    "cloud-init configuration file."
                )
            else:
                mount_point = "/mnt"
                self._log.debug(
                    "No mount point found from cloud-init configuration file. Use /mnt."
                )
        else:
            self._log.debug("Disk handled by waagent.")
            mount_point = self._node.tools[Waagent].get_resource_disk_mount_point()
        return mount_point

    def _is_resource_disk(self, disk: DiskInfo) -> bool:
        # check if the disk is a resource disk
        if disk.mountpoint == "/mnt/resource":
            return True

        return any(
            partition.mountpoint == "/mnt/resource" for partition in disk.partitions
        )

    def _is_remote_data_disk(self, disk: str) -> bool:
        # If disk_controller_type == NVME
        nvme = self._node.features[Nvme]
        if self.get_os_disk_controller_type() == schema.DiskControllerType.NVME:
            os_disk_namespace = nvme.get_nvme_os_disk_namespace()
            if disk == os_disk_namespace:
                return False

            # First, try model-based detection. Azure remote disks (OS + data)
            # use "MSFT NVMe Accelerator" model, while local NVMe resource disks
            # use "Microsoft NVMe Direct Disk". This handles VM types where
            # remote data disks are on different controllers than the OS disk
            nvme_cli = self._node.tools[Nvmecli]
            device_models = nvme_cli.get_device_models()
            if device_models:
                model = device_models.get(disk, "")
                if model:
                    # "MSFT NVMe Accelerator" = remote disk (OS + data)
                    # "Microsoft NVMe Direct Disk" = local NVMe resource disk
                    return "nvme accelerator" in model.lower()

            # Fallback: legacy behavior — assume all remote disks share
            # the same NVMe controller as the OS disk
            os_disk_controller = nvme.get_nvme_os_disk_controller()
            if disk.startswith(os_disk_controller):
                return True
            return False

        # If disk_controller_type == SCSI
        azure_scsi_disks = self._get_scsi_data_disks()
        return disk in azure_scsi_disks

    def _get_raw_data_disks_bsd(self) -> List[str]:
        disks = self._node.tools[Lsblk].get_disks()

        # Remove os disk and resource disk
        data_disks = [
            disk.device_name
            for disk in disks
            if not disk.is_os_disk and not self._is_resource_disk(disk)
        ]

        return data_disks

    def get_ephemeral_disk_placement_type(self) -> Any:
        azure_platform: AzurePlatform = self._platform  # type: ignore
        vm = get_vm(azure_platform, self._node)
        return vm.storage_profile.os_disk.diff_disk_settings.placement


def get_azure_disk_type(disk_type: schema.DiskType) -> str:
    assert isinstance(disk_type, schema.DiskType), (
        "the disk_type must be one value when calling get_disk_type. "
        f"But it's {disk_type}"
    )

    result = _disk_type_mapping.get(disk_type, None)
    assert result, f"unknown disk type: {disk_type}"

    return result


_disk_type_mapping: Dict[schema.DiskType, str] = {
    schema.DiskType.Ephemeral: "Ephemeral",
    schema.DiskType.PremiumSSDLRS: "Premium_LRS",
    schema.DiskType.PremiumV2SSDLRS: "PremiumV2_LRS",
    schema.DiskType.StandardHDDLRS: "Standard_LRS",
    schema.DiskType.StandardSSDLRS: "StandardSSD_LRS",
    schema.DiskType.UltraSSDLRS: "UltraSSD_LRS",
}


class Resize(AzureFeatureMixin, features.Resize):
    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        return schema.FeatureSettings.create(cls.name())

    @retry(ResourceExistsError, tries=5, delay=2, backoff=1.5)  # type: ignore
    def _update_vm_size(
        self,
        compute_client: Any,
        resource_group_name: str,
        vm_name: str,
        vm_update: VirtualMachineUpdate,
    ) -> Any:
        """Helper method to update VM size with retry logic."""
        return compute_client.virtual_machines.begin_update(
            resource_group_name=resource_group_name,
            vm_name=vm_name,
            parameters=vm_update,
        )

    def resize(
        self, resize_action: ResizeAction = ResizeAction.IncreaseCoreCount
    ) -> Tuple[schema.NodeSpace, str, str]:
        platform: AzurePlatform = self._platform  # type: ignore
        compute_client = get_compute_client(platform)
        node_context = get_node_context(self._node)
        origin_vm_size, new_vm_size_info = self._select_vm_size(resize_action)

        # Creating parameter for VM Operations API call
        hardware_profile = HardwareProfile(vm_size=new_vm_size_info.vm_size)
        vm_update = VirtualMachineUpdate(hardware_profile=hardware_profile)

        # Resizing with new Vm Size
        lro_poller = self._update_vm_size(
            compute_client,
            node_context.resource_group_name,
            node_context.vm_name,
            vm_update,
        )

        # Waiting for the Long Running Operation to finish
        wait_operation(lro_poller, time_out=1200)

        self._node.close()
        new_capability = copy.deepcopy(new_vm_size_info.capability)
        self._node.capability = cast(schema.Capability, new_capability)
        return new_capability, origin_vm_size, new_vm_size_info.vm_size

    def _compare_disk_property(
        self,
        candidate_size: AzureCapability,
        current_vm_size: AzureCapability,
        property_name: str,
    ) -> bool:
        assert candidate_size.capability
        assert current_vm_size.capability
        assert candidate_size.capability.disk
        assert current_vm_size.capability.disk
        candidate_value = getattr(candidate_size.capability.disk, property_name, None)
        current_value = getattr(current_vm_size.capability.disk, property_name, None)
        if candidate_value is None or current_value is None:
            return False
        # If both values are iterable (list or set), check if there's any match
        if isinstance(candidate_value, (list, set)):
            return any(dc_type in candidate_value for dc_type in current_value)
        # Otherwise, do a simple direct comparison
        if isinstance(candidate_value, AzureDiskOptionSettings) and isinstance(
            current_value, AzureDiskOptionSettings
        ):
            return candidate_value == current_value
        return False

    def _compare_architecture(
        self,
        candidate_size: AzureCapability,
        current_vm_size: AzureCapability,
    ) -> bool:
        assert candidate_size.capability
        assert current_vm_size.capability
        assert current_vm_size.capability.features
        assert candidate_size.capability.features
        current_arch = next(
            (
                feature
                for feature in current_vm_size.capability.features
                if feature.type == ArchitectureSettings.type
            ),
            None,
        )
        candidate_arch = next(
            (
                feature
                for feature in candidate_size.capability.features
                if feature.type == ArchitectureSettings.type
            ),
            None,
        )
        if isinstance(current_arch, ArchitectureSettings) and isinstance(
            candidate_arch, ArchitectureSettings
        ):
            return current_arch.arch == candidate_arch.arch
        return False

    def _compare_size_generation(
        self,
        candidate_size: AzureCapability,
        current_vm_size: AzureCapability,
    ) -> bool:
        assert candidate_size.capability
        assert current_vm_size.capability
        assert current_vm_size.capability.features
        assert candidate_size.capability.features
        current_gen = next(
            (
                feature
                for feature in current_vm_size.capability.features
                if feature.type == HyperVGenerationSettings.type
            ),
            None,
        )
        candidate_gen = next(
            (
                feature
                for feature in candidate_size.capability.features
                if feature.type == HyperVGenerationSettings.type
            ),
            None,
        )

        if isinstance(current_gen, HyperVGenerationSettings) and isinstance(
            candidate_gen, HyperVGenerationSettings
        ):
            result = search_space.check_setspace(current_gen.gen, candidate_gen.gen)
            return result.result
        return False

    def _compare_network_interface(
        self, candidate_size: AzureCapability, current_vm_size: AzureCapability
    ) -> bool:
        assert candidate_size.capability
        assert current_vm_size.capability
        assert current_vm_size.capability.network_interface
        assert candidate_size.capability.network_interface
        current_network_interface = current_vm_size.capability.network_interface
        assert_that(current_network_interface).described_as(
            "current_network_interface is not of type NetworkInterfaceOptionSettings."
        ).is_instance_of(schema.NetworkInterfaceOptionSettings)
        current_data_path = current_network_interface.data_path
        candidate_network_interface = candidate_size.capability.network_interface
        assert_that(candidate_network_interface).described_as(
            "candidate_network_interface is not of type NetworkInterfaceOptionSettings."
        ).is_instance_of(schema.NetworkInterfaceOptionSettings)
        candidate_data_path = candidate_network_interface.data_path

        # If current VM has accelerated networking enabled
        # check that the candidate also has it enabled
        if schema.NetworkDataPath.Sriov in current_data_path:  # type: ignore
            return schema.NetworkDataPath.Sriov in candidate_data_path  # type: ignore
        return True

    def _compare_core_count(
        self,
        candidate_size: AzureCapability,
        current_vm_size: AzureCapability,
        resize_action: ResizeAction,
    ) -> bool:
        assert candidate_size.capability
        assert current_vm_size.capability
        assert current_vm_size.capability.core_count
        assert candidate_size.capability.core_count

        candidate_core_count = candidate_size.capability.core_count
        current_core_count = current_vm_size.capability.core_count
        if (
            resize_action == ResizeAction.IncreaseCoreCount
            and candidate_core_count < current_core_count  # type: ignore
        ):
            return False
        if (
            resize_action == ResizeAction.DecreaseCoreCount
            and candidate_core_count > current_core_count  # type: ignore
        ):
            return False
        return True

    def _get_actual_disk_controller_type(
        self,
    ) -> Optional[schema.DiskControllerType]:
        # Get the actual disk controller type the VM is using (from Azure API,
        # works even when VM is stopped). This may differ from the VM SIZE's
        # supported types — e.g. a size supports {SCSI, NVMe} but the deployed
        # VM uses SCSI. We must ensure the candidate also supports the actual
        # controller type, not just any overlapping type.
        try:
            node_disk = self._node.features[features.Disk]
            hw_dc_type = node_disk.get_hardware_disk_controller_type()
            if hw_dc_type:
                dc_type = schema.DiskControllerType(hw_dc_type)
                self._log.debug(f"actual hardware disk controller type: {dc_type}")
                return dc_type
        except (
            LisaException,
            ValueError,
            AttributeError,
            HttpResponseError,
            ResourceNotFoundError,
            ClientAuthenticationError,
        ) as e:
            self._log.debug(
                f"could not determine actual disk controller type, "
                f"falling back to VM size capability comparison: {e}"
            )
        return None

    def _check_actual_disk_controller_type(
        self,
        candidate_size: "AzureCapability",
        actual_disk_controller_type: Optional[schema.DiskControllerType],
    ) -> bool:
        # Check against the actual hardware disk controller type.
        # The capability comparison checks for overlap between VM SIZE
        # capabilities (e.g. current supports {SCSI,NVMe} and candidate
        # supports {NVMe} -> overlap exists). But if the VM is actually
        # using SCSI, resizing to an NVMe-only size will fail.
        if not actual_disk_controller_type:
            return True

        candidate_dc_types = getattr(
            candidate_size.capability.disk, "disk_controller_type", None
        )
        if not candidate_dc_types:
            return True

        if isinstance(candidate_dc_types, search_space.SetSpace):
            return actual_disk_controller_type in candidate_dc_types
        if isinstance(candidate_dc_types, schema.DiskControllerType):
            return candidate_dc_types == actual_disk_controller_type

        return True

    def _get_actual_security_profile(self) -> Optional[SecurityProfileType]:
        # Read the security profile the source VM was actually deployed with
        # (a concrete value), as opposed to what the SKU advertises in its
        # capability SetSpace. Resizing a CVM-deployed VM to a SKU whose
        # advertised SetSpace includes CVM AND Standard is fine; resizing
        # to a SKU that only advertises Standard will be rejected by Azure
        # with PropertyChangeNotAllowed.
        if not self._node.capability.features:
            return None
        for feature in self._node.capability.features:
            if feature.type != SecurityProfileSettings.type:
                continue
            if not isinstance(feature, SecurityProfileSettings):
                continue
            sp = feature.security_profile
            if isinstance(sp, SecurityProfileType):
                return sp
            if isinstance(sp, search_space.SetSpace):
                items = list(sp)
                if len(items) == 1:
                    return items[0]
            return None
        return None

    def _compare_security_profile(
        self,
        candidate_size: "AzureCapability",
        actual_security_profile: Optional[SecurityProfileType],
    ) -> bool:
        # The candidate SKU must support the source VM's deployed security
        # profile (CVM, TrustedLaunch/SecureBoot, Stateless, Standard).
        # Without this filter, the random selector can pick a non-CVM SKU as
        # a resize target for a CVM VM, and every retry will fail with
        # PropertyChangeNotAllowed.
        if not actual_security_profile:
            return True
        assert candidate_size.capability
        assert candidate_size.capability.features
        candidate_sp = next(
            (
                feature
                for feature in candidate_size.capability.features
                if feature.type == SecurityProfileSettings.type
            ),
            None,
        )
        if not isinstance(candidate_sp, SecurityProfileSettings):
            return True
        cand_profiles = candidate_sp.security_profile
        if isinstance(cand_profiles, search_space.SetSpace):
            return actual_security_profile in cand_profiles
        if isinstance(cand_profiles, SecurityProfileType):
            return cand_profiles == actual_security_profile
        return True

    def _is_candidate_size_valid(
        self,
        candidate_size: "AzureCapability",
        current_vm_size: "AzureCapability",
        resize_action: ResizeAction,
        actual_disk_controller_type: Optional[schema.DiskControllerType],
        actual_security_profile: Optional[SecurityProfileType],
    ) -> bool:
        return (
            self._compare_architecture(candidate_size, current_vm_size)
            and all(
                self._compare_disk_property(candidate_size, current_vm_size, prop)
                for prop in ["disk_controller_type", "os_disk_type", "data_disk_type"]
            )
            and self._check_actual_disk_controller_type(
                candidate_size, actual_disk_controller_type
            )
            and self._compare_security_profile(candidate_size, actual_security_profile)
            and self._compare_size_generation(candidate_size, current_vm_size)
            and self._compare_network_interface(candidate_size, current_vm_size)
            and self._compare_core_count(candidate_size, current_vm_size, resize_action)
        )

    def _select_vm_size(
        self, resize_action: ResizeAction = ResizeAction.IncreaseCoreCount
    ) -> Tuple[str, "AzureCapability"]:
        platform: AzurePlatform = self._platform  # type: ignore
        compute_client = get_compute_client(platform)
        node_context = get_node_context(self._node)
        node_runbook = self._node.capability.get_extended_runbook(AzureNodeSchema)

        # Get list of vm sizes that the current resource group can use
        available_sizes = compute_client.virtual_machines.list_available_sizes(
            node_context.resource_group_name, node_context.vm_name
        )
        # Get list of vm sizes available in the current location
        location_info = platform.get_location_info(node_runbook.location, self._log)
        capabilities = [value for _, value in location_info.capabilities.items()]
        # Filter out the vm sizes that are not available for IaaS deployment.
        # Without this filter, SKUs such as ``Standard_D1_v2_Internal`` may
        # be picked as resize targets and the subsequent VM update fails with
        # ``does not support IaaS deployments``.
        filter_capabilities = [
            capability
            for capability in capabilities
            if any(
                cap
                for cap in capability.resource_sku["capabilities"]
                if cap["name"] == "VMDeploymentTypes" and "IaaS" in cap["value"]
            )
        ]
        sorted_sizes = platform.get_sorted_vm_sizes(filter_capabilities, self._log)

        current_vm_size = next(
            (x for x in sorted_sizes if x.vm_size == node_runbook.vm_size),
            None,
        )
        assert current_vm_size, "cannot find current vm size in eligible list"

        # Intersection of available_sizes and eligible_sizes
        avail_eligible_intersect: List[AzureCapability] = []
        # Populating avail_eligible_intersect with vm sizes that are available in the
        # current location and that are available for the current vm size to resize to
        for size in available_sizes:
            vm_size_name = size.as_dict()["name"]
            if vm_size_name.startswith(("Standard_", "Basic_")):
                # Getting eligible vm sizes and their capability data
                new_vm_size = next(
                    (x for x in sorted_sizes if x.vm_size == vm_size_name), None
                )
                if not new_vm_size:
                    continue

                avail_eligible_intersect.append(new_vm_size)

        current_core_count = current_vm_size.capability.core_count
        assert_that(current_core_count).described_as(
            "Didn't return an integer to represent the current VM size core count."
        ).is_instance_of(int)
        assert current_vm_size.capability.features

        actual_disk_controller_type = self._get_actual_disk_controller_type()
        actual_security_profile = self._get_actual_security_profile()

        # Filter candidate vm sizes that can't be resized to
        avail_eligible_intersect = [
            candidate
            for candidate in avail_eligible_intersect
            if self._is_candidate_size_valid(
                candidate,
                current_vm_size,
                resize_action,
                actual_disk_controller_type,
                actual_security_profile,
            )
        ]

        if not avail_eligible_intersect:
            raise LisaException(
                f"current vm size: {current_vm_size.vm_size},"
                f" no available size for resizing with {resize_action} setting."
            )

        # Choose random size from the list to resize to
        index = randint(0, len(avail_eligible_intersect) - 1)
        resize_vm_size_info = avail_eligible_intersect[index]
        origin_vm_size = node_runbook.vm_size
        node_runbook.vm_size = resize_vm_size_info.vm_size
        node_runbook.location = resize_vm_size_info.location
        resize_vm_size_info.capability.set_extended_runbook(node_runbook)
        self._log.info(f"New vm size: {resize_vm_size_info.vm_size}")
        return origin_vm_size, resize_vm_size_info


class Hibernation(AzureFeatureMixin, features.Hibernation):
    _hibernation_properties = """
        {
            "additionalCapabilities": {
                "hibernationEnabled": "true"
            }
        }
        """

    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        super()._initialize(*args, **kwargs)
        self._initialize_information(self._node)

    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        raw_capabilities: Any = kwargs.get("raw_capabilities")
        resource_sku: Any = kwargs.get("resource_sku")

        if (
            resource_sku.family.casefold()
            in [
                "standarddsv5family",
                "standardddsv5family",
                "standarddasv5family",
                "standarddadsv5family",
                "standardebdsv5family",
                "standardesv5family",
                "standardBsv2Family",
            ]
            or raw_capabilities.get("HibernationSupported", None) == "True"
        ):
            return HibernationSettings()

        return None

    @classmethod
    def _enable_hibernation(cls, *args: Any, **kwargs: Any) -> None:
        parameters = cast(AzureArmParameter, kwargs.get("arm_parameters"))
        if (
            parameters.availability_options.availability_type
            == AvailabilityType.AvailabilitySet
        ):
            raise SkippedException(
                "Hibernation cannot be enabled on Virtual Machines created in an"
                " Availability Set."
            )
        template: Any = kwargs.get("template")
        log = cast(Logger, kwargs.get("log"))
        log.debug("updating arm template to support vm hibernation.")
        resources = template["resources"]
        if isinstance(resources, dict):
            resources = list(resources.values())
        virtual_machines = find_by_name(resources, "Microsoft.Compute/virtualMachines")
        virtual_machines["properties"].update(json.loads(cls._hibernation_properties))


@dataclass_json()
@dataclass()
class SecurityProfileSettings(features.SecurityProfileSettings):
    disk_encryption_set_id: str = field(
        default="",
        metadata=field_metadata(
            required=False,
        ),
    )

    def __hash__(self) -> int:
        return hash(self._get_key())

    def _get_key(self) -> str:
        return (
            f"{self.type}/{self.security_profile}/"
            f"{self.encrypt_disk}/{self.disk_encryption_set_id}"
        )

    def _call_requirement_method(
        self, method: RequirementMethod, capability: Any
    ) -> Any:
        super_value: SecurityProfileSettings = super()._call_requirement_method(
            method, capability
        )
        value = SecurityProfileSettings()
        value.security_profile = super_value.security_profile
        value.encrypt_disk = super_value.encrypt_disk

        if self.disk_encryption_set_id:
            value.disk_encryption_set_id = self.disk_encryption_set_id
        else:
            value.disk_encryption_set_id = capability.disk_encryption_set_id

        return value


class SecurityProfile(AzureFeatureMixin, features.SecurityProfile):
    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        super()._initialize(*args, **kwargs)
        self._initialize_information(self._node)

    @classmethod
    def settings_type(cls) -> Type[schema.FeatureSettings]:
        return SecurityProfileSettings

    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        raw_capabilities: Any = kwargs.get("raw_capabilities")
        resource_sku: Any = kwargs.get("resource_sku")
        security_profile_capabilities: List[SecurityProfileType] = [
            SecurityProfileType.Standard
        ]
        encrypt_capability: List[bool] = [False]

        gen_value = raw_capabilities.get("HyperVGenerations", None)
        cvm_value = raw_capabilities.get("ConfidentialComputingType", None)
        # https://learn.microsoft.com/en-us/azure/virtual-machines/trusted-launch#limitations # noqa: E501
        if resource_sku.family.casefold() not in [
            "standardmsfamily",
            "standardmdsmediummemoryv2family",
            "standardmsmediummemoryv2family",
            "standardmsv2family",
        ]:
            # https://learn.microsoft.com/en-us/azure/virtual-machines/trusted-launch#how-can-i-find-vm-sizes-that-support-trusted-launch # noqa: E501
            if (
                gen_value
                and ("V2" in str(gen_value))
                and raw_capabilities.get("TrustedLaunchDisabled", "False") == "False"
            ):
                security_profile_capabilities.append(SecurityProfileType.SecureBoot)

        if cvm_value and cvm_value.casefold() == "snp":
            security_profile_capabilities.append(SecurityProfileType.CVM)
            encrypt_capability.append(True)
        if cvm_value and cvm_value.casefold() == "tdx":
            security_profile_capabilities.append(SecurityProfileType.CVM)
            security_profile_capabilities.append(SecurityProfileType.Stateless)
            encrypt_capability.append(True)
        if SecurityProfileType.SecureBoot in security_profile_capabilities:
            security_profile_capabilities.append(
                SecurityProfileType.TrustedLaunchNoSecureBoot
            )
        return SecurityProfileSettings(
            security_profile=search_space.SetSpace(True, security_profile_capabilities),
            encrypt_disk=search_space.SetSpace(True, encrypt_capability),
        )

    @classmethod
    def create_image_requirement(
        cls, image: schema.ImageSchema
    ) -> Optional[schema.FeatureSettings]:
        assert isinstance(image, AzureImageSchema), f"actual: {type(image)}"
        if image.security_profile:
            return SecurityProfileSettings(security_profile=image.security_profile)
        return None

    @classmethod
    def on_before_deployment(cls, *args: Any, **kwargs: Any) -> None:
        environment = cast(Environment, kwargs.get("environment"))
        arm_parameters = cast(AzureArmParameter, kwargs.get("arm_parameters"))

        assert len(environment.nodes._list) == len(arm_parameters.nodes)
        for node, node_parameters in zip(environment.nodes._list, arm_parameters.nodes):
            assert node.capability.features

            security_profile = [
                feature_setting
                for feature_setting in node.capability.features.items
                if feature_setting.type == FEATURE_NAME_SECURITY_PROFILE
            ]
            if not security_profile:
                continue

            settings = security_profile[0]
            assert isinstance(settings, SecurityProfileSettings)
            assert isinstance(settings.security_profile, SecurityProfileType)
            assert isinstance(settings.encrypt_disk, bool)

            # Set Security Type and Encryption Type
            # microsoft.compute/virtualmachines
            #     SecurityProfile.securityType =
            #         {'TrustedLaunch', 'ConfidentialVM', ''}
            #     VMDiskSecurityProfile.securityEncryptionType =
            #         {'DiskWithVMGuestState', 'NonPersistedTPM', 'VMGuestStateOnly'}
            # microsoft.compute/disks (Replaces VMDiskSecurityProfile for VHDs)
            #     DiskSecurityProfile.securityType =
            #         {ConfidentialVM_DiskEncryptedWithCustomerKey',
            #         'ConfidentialVM_DiskEncryptedWithPlatformKey',
            #         'ConfidentialVM_NonPersistedTPM',
            #         'ConfidentialVM_VMGuestStateOnlyEncryptedWithPlatformKey',
            #         'TrustedLaunch'}
            is_vhd = bool(node_parameters.vhd)
            if SecurityProfileType.Standard == settings.security_profile:
                node_parameters.security_profile["security_type"] = ""
            elif (
                SecurityProfileType.TrustedLaunchNoSecureBoot
                == settings.security_profile
            ):
                node_parameters.security_profile["secure_boot"] = False
                node_parameters.security_profile["security_type"] = "TrustedLaunch"
                node_parameters.security_profile["encryption_type"] = "TrustedLaunch"
            elif SecurityProfileType.SecureBoot == settings.security_profile:
                node_parameters.security_profile["secure_boot"] = True
                node_parameters.security_profile["security_type"] = "TrustedLaunch"
                node_parameters.security_profile["encryption_type"] = "TrustedLaunch"
            elif SecurityProfileType.Stateless == settings.security_profile:
                node_parameters.security_profile["secure_boot"] = True
                node_parameters.security_profile["security_type"] = "ConfidentialVM"
                node_parameters.security_profile["encryption_type"] = (
                    "ConfidentialVM_NonPersistedTPM" if is_vhd else "NonPersistedTPM"
                )
            elif SecurityProfileType.CVM == settings.security_profile:
                node_parameters.security_profile["secure_boot"] = True
                node_parameters.security_profile["security_type"] = "ConfidentialVM"
                if settings.encrypt_disk:
                    if settings.disk_encryption_set_id:
                        node_parameters.security_profile["encryption_type"] = (
                            "ConfidentialVM_DiskEncryptedWithCustomerKey"
                            if is_vhd
                            else "DiskWithVMGuestState"
                        )
                    else:
                        node_parameters.security_profile["encryption_type"] = (
                            "ConfidentialVM_DiskEncryptedWithPlatformKey"
                            if is_vhd
                            else "DiskWithVMGuestState"
                        )
                else:
                    node_parameters.security_profile["encryption_type"] = (
                        "ConfidentialVM_VMGuestStateOnlyEncryptedWithPlatformKey"
                        if is_vhd
                        else "VMGuestStateOnly"
                    )

            # Disk Encryption Set ID
            node_parameters.security_profile[
                "disk_encryption_set_id"
            ] = settings.disk_encryption_set_id

            # Return Skipped Exception if security profile is set on Gen 1 VM
            if node_parameters.security_profile["security_type"] == "":
                node_parameters.security_profile.clear()
            elif node_parameters.image and 1 == node_parameters.image.hyperv_generation:
                raise SkippedException(
                    f"{settings.security_profile} " "can only be set on gen2 image/vhd."
                )


availability_type_priority: List[AvailabilityType] = [
    AvailabilityType.NoRedundancy,
    AvailabilityType.AvailabilitySet,
    AvailabilityType.AvailabilityZone,
]


class AvailabilitySettings(features.AvailabilitySettings):
    def _resolve_availability_type_by_priority(
        self, arm_parameters: Optional[AvailabilityArmParameter] = None
    ) -> AvailabilityType:
        if isinstance(self.availability_type, AvailabilityType):
            return self.availability_type
        if arm_parameters:
            if (
                arm_parameters.availability_set_properties
                or arm_parameters.availability_set_tags
            ) and AvailabilityType.AvailabilitySet in self.availability_type:
                return AvailabilityType.AvailabilitySet
            elif (
                arm_parameters.availability_zones
                and AvailabilityType.AvailabilityZone in self.availability_type
            ):
                return AvailabilityType.AvailabilityZone
        for option in availability_type_priority:
            if option in self.availability_type:
                return option
        raise LisaException(
            "Could not resolve availability option."
            f"Availability Options: {self.availability_type}"
        )


class Availability(AzureFeatureMixin, features.Availability):
    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        super()._initialize(*args, **kwargs)
        self._initialize_information(self._node)

    @classmethod
    def settings_type(cls) -> Type[schema.FeatureSettings]:
        return AvailabilitySettings

    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        raw_capabilities: Any = kwargs.get("raw_capabilities")
        availability_settings: AvailabilitySettings = AvailabilitySettings()
        availability_settings.availability_type = search_space.SetSpace(
            True,
            [
                AvailabilityType.NoRedundancy,
                AvailabilityType.AvailabilitySet,
            ],
        )

        availability_zones = raw_capabilities.get("availability_zones", None)
        if availability_zones:
            availability_settings.availability_type.add(
                AvailabilityType.AvailabilityZone
            )
            set_space = decode_set_space_by_type(data=availability_zones, base_type=int)
            if not isinstance(set_space, search_space.SetSpace):
                raise LisaException(
                    f"Failed to parse availability zones: {availability_zones}."
                )
            availability_settings.availability_zones = set_space

        return availability_settings

    @classmethod
    def _resolve_configuration(
        cls,
        environment: Environment,
        settings: AvailabilitySettings,
        params: AvailabilityArmParameter,
    ) -> None:
        """
        Resolve Availability configuration based on the current environment
        1. Remove unsupported availability types when using ultra disk
        2. Automatically resolve the availability type based on priority
        3. Select and validate an availability zone if applicable
        """
        assert isinstance(settings.availability_type, search_space.SetSpace)

        # Ultra Disk does not support Availability Sets
        assert environment.capability.nodes
        assert environment.capability.nodes[0].disk
        is_ultra_disk = (
            environment.capability.nodes[0].disk.data_disk_type
            == schema.DiskType.UltraSSDLRS
        )
        if is_ultra_disk:
            settings.availability_type.discard(AvailabilityType.AvailabilitySet)
            # If a region supports Ultra Disk in availability zones,
            # then availability zones must be used
            if AvailabilityType.AvailabilityZone in settings.availability_type:
                settings.availability_type.discard(AvailabilityType.NoRedundancy)

        # Set ARM parameters based on min capability
        if params.availability_type == AvailabilityType.Default:
            params.availability_type = settings._resolve_availability_type_by_priority(
                params
            ).value
        if (
            params.availability_zones
            and params.availability_type == AvailabilityType.AvailabilityZone
        ):
            params.availability_zones = [
                zone
                for zone in params.availability_zones
                if zone in settings.availability_zones
            ]
            if not params.availability_zones:
                raise SkippedException(
                    "Invalid zones provided. "
                    "This SKU in this location supports zones: "
                    f"{settings.availability_zones}. "
                )
        elif settings.availability_zones:
            params.availability_zones = [settings.availability_zones.items[0]]

        assert params.availability_type in [type.value for type in AvailabilityType], (
            "Not a valid Availability Type: " f"{params.availability_type}"
        )

        if not (
            AvailabilityType(params.availability_type) in settings.availability_type
        ):
            raise SkippedException(
                f"Availability Type "
                f"'{params.availability_type}' "
                "is not supported in the current configuration. "
                "Please select one of "
                f"{[type.value for type in settings.availability_type.items]}. "
                "The supported availability types is affected by disk type, "
                "location, and test case requirements."
            )

    @classmethod
    def on_before_deployment(cls, *args: Any, **kwargs: Any) -> None:
        environment = cast(Environment, kwargs.get("environment"))
        arm_parameters = cast(AzureArmParameter, kwargs.get("arm_parameters"))
        settings = cast(AvailabilitySettings, kwargs.get("settings"))
        params = arm_parameters.availability_options

        try:
            assert environment.runbook.nodes_requirement
            assert environment.runbook.nodes_requirement[0].extended_schemas
            is_maximize_capability = environment.runbook.nodes_requirement[
                0
            ].extended_schemas["azure"]["maximize_capability"]
        except (KeyError, IndexError, AssertionError):
            is_maximize_capability = False

        if not is_maximize_capability:
            cls._resolve_configuration(environment, settings, params)

        # If the availability_type is still set to Default, then
        # resolve the default without considering capabilities
        if params.availability_type == AvailabilityType.Default:
            params.availability_type = (
                AvailabilityType.AvailabilitySet.value
                if params.availability_set_tags or params.availability_set_properties
                else AvailabilityType.NoRedundancy.value
            )

        # Once the availability type has been determined, clear the unecessary
        # fields for clarity
        if params.availability_type == AvailabilityType.AvailabilitySet:
            params.availability_zones.clear()
            if "platformFaultDomainCount" not in params.availability_set_properties:
                params.availability_set_properties["platformFaultDomainCount"] = 1
            if "platformUpdateDomainCount" not in params.availability_set_properties:
                params.availability_set_properties["platformUpdateDomainCount"] = 1
        elif params.availability_type == AvailabilityType.AvailabilityZone:
            if not params.availability_zones:
                raise SkippedException(
                    "Availability Zone is selected, but no zone was provided. "
                    "Please consider one of the following\n"
                    "1. Providing availability_zones in the runbook\n"
                    "2. Selecting a different availability_type in the runbook\n"
                    "3. Setting maximize_capability to false "
                    "so the zone can be selected automatically."
                )
            params.availability_zones = [params.availability_zones[0]]
            params.availability_set_tags.clear()
            params.availability_set_properties.clear()
        else:
            params.availability_set_tags.clear()
            params.availability_set_properties.clear()
            params.availability_zones.clear()


class IsolatedResource(AzureFeatureMixin, features.IsolatedResource):
    # From https://docs.microsoft.com/en-us/azure/security/fundamentals/isolation-choices#compute-isolation # noqa: E501
    supported_vm_sizes = set(
        [
            "Standard_E80ids_v4",
            "Standard_E80is_v4",
            "Standard_E104i_v5",
            "Standard_E104is_v5",
            "Standard_E104id_v5",
            "Standard_E104ids_v5",
            "Standard_M192is_v2",
            "Standard_M192ims_v2",
            "Standard_M192ids_v2",
            "Standard_M192idms_v2",
            "Standard_F72s_v2",
            "Standard_M128ms",
            "Standard_E192ids_v6",
            # add custom vm sizes below,
        ]
    )

    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        resource_sku: Any = kwargs.get("resource_sku")

        if resource_sku.name in cls.supported_vm_sizes:
            return schema.FeatureSettings.create(cls.name())

        return None


class Hsm(AzureFeatureMixin, features.Hsm):
    """
    Azure Integrated HSM support for selected sizes with at least 8 vCPUs.

    Azure Integrated HSM overview:
    https://learn.microsoft.com/en-us/azure/security/fundamentals/azure-integrated-hardware-security-module-overview
    """

    supported_vm_sizes = {
        "Standard_D8as_v7",
        "Standard_D16as_v7",
        "Standard_D32as_v7",
        "Standard_D48as_v7",
        "Standard_D64as_v7",
        "Standard_D96as_v7",
        "Standard_D128as_v7",
        "Standard_D160as_v7",
        "Standard_D8ads_v7",
        "Standard_D16ads_v7",
        "Standard_D32ads_v7",
        "Standard_D48ads_v7",
        "Standard_D64ads_v7",
        "Standard_D96ads_v7",
        "Standard_D128ads_v7",
        "Standard_D160ads_v7",
        "Standard_E8as_v7",
        "Standard_E16as_v7",
        "Standard_E32as_v7",
        "Standard_E48as_v7",
        "Standard_E64as_v7",
        "Standard_E96as_v7",
        "Standard_E128as_v7",
        "Standard_E160as_v7",
        "Standard_E8ads_v7",
        "Standard_E16ads_v7",
        "Standard_E32ads_v7",
        "Standard_E48ads_v7",
        "Standard_E64ads_v7",
        "Standard_E96ads_v7",
        "Standard_E128ads_v7",
        "Standard_E160ads_v7",
    }

    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        resource_sku: Any = kwargs.get("resource_sku")

        if resource_sku.name in cls.supported_vm_sizes:
            return features.HsmSettings(
                is_enabled=search_space.SetSpace(True, [True, False])
            )
        return None

    @classmethod
    def on_before_deployment(cls, *args: Any, **kwargs: Any) -> None:
        environment = cast(Environment, kwargs.get("environment"))
        arm_parameters = cast(AzureArmParameter, kwargs.get("arm_parameters"))

        assert len(environment.nodes._list) == len(arm_parameters.nodes)
        for node, node_parameters in zip(environment.nodes._list, arm_parameters.nodes):
            if not node.capability.features:
                continue
            settings = get_feature_settings_by_name(
                cls.name(), node.capability.features, ignore_error=True
            )
            if settings is None:
                continue
            assert isinstance(settings, features.HsmSettings)
            assert isinstance(settings.is_enabled, bool)
            if settings.is_enabled:
                node_parameters.vm_tags[
                    "platformsettings.host_environment.AzureIntegratedHSM"
                ] = "True"


class ACC(AzureFeatureMixin, features.ACC):
    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        resource_sku: Any = kwargs.get("resource_sku")

        if resource_sku.family.casefold() in [
            "standarddcsv2family",
            "standarddcsv3family",
        ]:
            return schema.FeatureSettings.create(cls.name())
        return None


class CVMNestedVirtualization(AzureFeatureMixin, features.CVMNestedVirtualization):
    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        resource_sku: Any = kwargs.get("resource_sku")

        # add vm which support nested confidential virtualization
        # https://learn.microsoft.com/en-us/azure/virtual-machines/dcasccv5-dcadsccv5-series
        # https://learn.microsoft.com/en-us/azure/virtual-machines/ecasccv5-ecadsccv5-series
        if resource_sku.family.casefold() in [
            "standarddcaccv5family",
            "standardecaccv5family",
            "standarddcadccv5family",
            "standardecadccv5family",
        ]:
            return schema.FeatureSettings.create(cls.name())
        return None


class NestedVirtualization(AzureFeatureMixin, features.NestedVirtualization):
    # List of compiled regex patterns for VM families that support nested virtualization
    _SUPPORTED_VM_PATTERNS = [
        # Pattern for E-series with 'b' prefix and 's' suffix: ebsv, ebdsv
        re.compile(r"^standardebd?sv\d+family$", re.IGNORECASE),
        # Pattern for E-series with optional 'd' and 's' suffix: esv, edsv
        re.compile(r"^standarded?sv\d+family$", re.IGNORECASE),
        # Pattern for E-series with 'd' but no 's': edv (matches edv4, edv5, etc.)
        re.compile(r"^standardedv\d+family$", re.IGNORECASE),
        # Pattern for E-series base variants: ev (matches ev3, ev4, ev5, etc.)
        re.compile(r"^standardev\d+family$", re.IGNORECASE),
    ]

    @classmethod
    def _get_supported_vm_families(cls) -> List[str]:
        return [
            "standardddsv5family",
            "standardddv4family",
            "standardddv5family",
            "standarddsv3family",
            "standarddsv4family",
            "standarddsv5family",
            "standarddv3family",
            "standarddv4family",
            "standarddv5family",
            "standarddadsv5family",
            "standarddasv5family",
            "standardddsv4family",
            "standardeiv5family",
            "standardeadsv5family",
            "standardeasv5family",
            "standardxeidsv4family",
            "standardxeisv4family",
            "standardfsv2family",
            "standardfxmdvsfamily",
            "standardlasv3family",
            "standardlsv3family",
            "standardmsfamily",
            "standardmsmediummemoryv2family",
        ]

    @classmethod
    def _get_supported_vm_patterns(cls) -> List[Pattern[str]]:
        return cls._SUPPORTED_VM_PATTERNS

    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        resource_sku: Any = kwargs.get("resource_sku")

        family_lower = resource_sku.family.casefold()

        if family_lower in cls._get_supported_vm_families():
            return schema.FeatureSettings.create(cls.name())

        patterns = cls._get_supported_vm_patterns()
        matches = find_patterns_in_lines(family_lower, patterns)

        for pattern_matches in matches:
            if pattern_matches:
                return schema.FeatureSettings.create(cls.name())

        return None


class Nvme(AzureFeatureMixin, features.Nvme):
    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        raw_capabilities: Any = kwargs.get("raw_capabilities")

        # Derive NVMe disk count directly from Azure SKU capabilities:
        #   NvmeDiskSizeInMiB     - total NVMe storage capacity across all disks
        #   NvmeSizePerDiskInMiB  - capacity of a single NVMe disk
        # disk_count = NvmeDiskSizeInMiB // NvmeSizePerDiskInMiB
        if raw_capabilities:
            nvme_disk_size = raw_capabilities.get("NvmeDiskSizeInMiB", "0")
            nvme_size_per_disk = raw_capabilities.get("NvmeSizePerDiskInMiB", "0")
            nvme_disk_size_int = int(nvme_disk_size) if nvme_disk_size.isdigit() else 0
            nvme_size_per_disk_int = (
                int(nvme_size_per_disk) if nvme_size_per_disk.isdigit() else 0
            )
            if nvme_disk_size_int and nvme_size_per_disk_int:
                nvme = features.NvmeSettings()
                nvme.disk_count = nvme_disk_size_int // nvme_size_per_disk_int
                return nvme

        return None


class Nfs(AzureFeatureMixin, features.Nfs):
    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        return schema.FeatureSettings.create(cls.name())

    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        super()._initialize(*args, **kwargs)
        self._initialize_information(self._node)
        self.storage_account_name: str = ""
        self.file_share_name: str = ""
        self._private_endpoint_name: str = ""

    def create_share(
        self,
        quota_in_gb: int = 100,
    ) -> None:
        platform: AzurePlatform = self._platform  # type: ignore
        node_context = self._node.capability.get_extended_runbook(AzureNodeSchema)
        location = node_context.location
        resource_group_name = self._resource_group_name
        random_str = generate_random_chars(string.ascii_lowercase + string.digits, 10)
        self.storage_account_name = f"lisasc{random_str}"
        self.file_share_name = f"lisa{random_str}fs"
        # Private endpoint name should be unique per storage account
        self._private_endpoint_name = f"{self.storage_account_name}-file-pe"

        # create storage account and file share
        check_or_create_storage_account(
            credential=platform.credential,
            subscription_id=platform.subscription_id,
            cloud=platform.cloud,
            account_name=self.storage_account_name,
            resource_group_name=resource_group_name,
            location=location,
            log=self._log,
            sku="Premium_LRS",
            kind="FileStorage",
            enable_https_traffic_only=False,
        )
        get_or_create_file_share(
            credential=platform.credential,
            subscription_id=platform.subscription_id,
            cloud=platform.cloud,
            account_name=self.storage_account_name,
            file_share_name=self.file_share_name,
            resource_group_name=resource_group_name,
            protocols="NFS",
            log=self._log,
            quota_in_gb=quota_in_gb,
        )

        storage_account_resource_id = (
            f"/subscriptions/{platform.subscription_id}/resourceGroups/"
            f"{resource_group_name}/providers/Microsoft.Storage/storageAccounts"
            f"/{self.storage_account_name}"
        )
        # get vnet and subnet id
        virtual_networks_dict: Dict[str, List[str]] = get_virtual_networks(
            platform, resource_group_name
        )
        virtual_networks_id = ""
        subnet_id = ""
        for vnet_id, subnet_ids in virtual_networks_dict.items():
            virtual_networks_id = vnet_id
            subnet_id = subnet_ids[0]
            break

        # create private endpoints - returns (ip, was_created)
        ipv4_address, _ = create_update_private_endpoints(
            platform,
            resource_group_name,
            location,
            subnet_id,
            storage_account_resource_id,
            ["file"],
            self._log,
            private_endpoint_name=self._private_endpoint_name,
        )
        # create private zone
        private_dns_zone_id = create_update_private_zones(
            platform, resource_group_name, self._log
        )
        # create records sets
        create_update_record_sets(
            platform, resource_group_name, str(ipv4_address), self._log
        )
        # create virtual network links for the private zone
        create_update_virtual_network_links(
            platform, resource_group_name, virtual_networks_id, self._log
        )
        # create private dns zone groups
        create_update_private_dns_zone_groups(
            platform=platform,
            resource_group_name=resource_group_name,
            private_dns_zone_id=str(private_dns_zone_id),
            log=self._log,
            private_endpoint_name=self._private_endpoint_name,
        )

    def delete_share(self) -> None:
        platform: AzurePlatform = self._platform  # type: ignore
        resource_group_name = self._resource_group_name
        delete_private_dns_zone_groups(
            platform,
            resource_group_name,
            self._log,
            private_endpoint_name=self._private_endpoint_name,
        )
        delete_virtual_network_links(platform, resource_group_name, self._log)
        delete_record_sets(platform, resource_group_name, self._log)
        delete_private_zones(platform, resource_group_name, self._log)
        delete_private_endpoints(
            platform,
            resource_group_name,
            self._log,
            private_endpoint_name=self._private_endpoint_name,
        )
        delete_file_share(
            platform.credential,
            platform.subscription_id,
            platform.cloud,
            self.storage_account_name,
            self.file_share_name,
            resource_group_name,
            self._log,
        )
        delete_storage_account(
            platform.credential,
            platform.subscription_id,
            platform.cloud,
            self.storage_account_name,
            resource_group_name,
            self._log,
        )


class AzureExtension(AzureFeatureMixin, Feature):
    RESOURCE_NOT_FOUND = re.compile(r"ResourceNotFound", re.M)
    _TYPE_HANDLER_VERSION_PATTERN = re.compile(
        r"^(?P<major>\d+)\.(?P<minor>\d+)"
        r"(?:\.(?P<patch>\d+)(?:\.(?P<revision>\d+))?)?$"
    )

    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        return schema.FeatureSettings.create(cls.name())

    def get(
        self,
        name: str = "",
    ) -> Any:
        platform: AzurePlatform = self._platform  # type: ignore
        compute_client = get_compute_client(platform)
        extension = compute_client.virtual_machine_extensions.get(
            resource_group_name=self._resource_group_name,
            vm_name=self._vm_name,
            vm_extension_name=name,
            expand="instanceView",
        )
        return extension

    @classmethod
    def normalize_type_handler_version(cls, version: str) -> Tuple[str, bool]:
        """
        Normalize a requested extension version for installation.

        Returns:
            Tuple[str, bool]:
            - normalized Major.Minor version for installation
            - True if the original version included a patch component
        """
        requested_version = version.strip()
        matched = cls._TYPE_HANDLER_VERSION_PATTERN.fullmatch(requested_version)
        if not matched:
            raise LisaException(
                "Invalid extension_version format. Expected 'Major.Minor' "
                "'Major.Minor.Patch', or 'Major.Minor.Patch.Revision', "
                f"got '{version}'."
            )

        normalized_version = f"{matched.group('major')}.{matched.group('minor')}"
        is_patch_version = matched.group("patch") is not None
        return normalized_version, is_patch_version

    @staticmethod
    def are_type_handler_versions_equal(
        expected_version: str, actual_version: str
    ) -> bool:
        """
        Compare extension versions while ignoring trailing zero components.

        Some Windows extensions report a four-part version such as ``1.45.0.0``
        even when the requested candidate version is ``1.45.0``.
        """

        def _normalize(version: str) -> Optional[Tuple[int, ...]]:
            parts = version.strip().split(".")
            if not parts or any(not part.isdigit() for part in parts):
                return None
            normalized = [int(part) for part in parts]
            while normalized and normalized[-1] == 0:
                normalized.pop()
            return tuple(normalized)

        expected = _normalize(expected_version)
        actual = _normalize(actual_version)
        return expected is not None and expected == actual

    def get_installed_type_handler_version(self, name: str) -> str:
        extension_obj = self.get(name=name)

        instance_view = getattr(extension_obj, "instance_view", None)
        version = getattr(instance_view, "type_handler_version", None)
        if version:
            return str(version)

        version = getattr(extension_obj, "type_handler_version", None)
        if version:
            return str(version)

        return str(getattr(extension_obj, "type_handler_version_name", "unknown"))

    def create_or_update(
        self,
        type_: str,
        name: str = "",
        tags: Optional[Dict[str, str]] = None,
        publisher: str = "Microsoft.Azure.Extensions",
        type_handler_version: str = "2.1",
        auto_upgrade_minor_version: Optional[bool] = None,
        enable_automatic_upgrade: Optional[bool] = None,
        force_update_tag: Optional[str] = None,
        settings: Optional[Dict[str, Any]] = None,
        protected_settings: Any = None,
        suppress_failures: Optional[bool] = None,
        timeout: int = 60 * 25,
    ) -> Any:
        platform: AzurePlatform = self._platform  # type: ignore
        compute_client = get_compute_client(platform)
        if not name:
            name = f"ext-{generate_random_chars()}"

        extension_parameters = VirtualMachineExtension(
            tags=tags,
            name=name,
            location=self._location,
            force_update_tag=force_update_tag,
            publisher=publisher,
            auto_upgrade_minor_version=auto_upgrade_minor_version,
            type_properties_type=type_,
            type_handler_version=type_handler_version,
            enable_automatic_upgrade=enable_automatic_upgrade,
            settings=settings,
            protected_settings=protected_settings,
            suppress_failures=suppress_failures,
        )

        if protected_settings:
            add_secret(
                str(extension_parameters.protected_settings),
                sub="***REDACTED***",
            )

        self._log.debug(f"extension_parameters: {extension_parameters.as_dict()}")

        operations = compute_client.virtual_machine_extensions.begin_create_or_update(
            resource_group_name=self._resource_group_name,
            vm_name=self._vm_name,
            vm_extension_name=name,
            extension_parameters=extension_parameters,
        )

        interval = 10
        timer = create_timer()
        while timeout >= timer.elapsed(False):
            extension = self.get(name=name)
            provisioning_state = str(extension.provisioning_state)

            if provisioning_state.lower() in ["failed", "succeeded"]:
                self._log.debug(
                    f"Extension '{name}' provision status is '{provisioning_state}'."
                    " Exiting loop."
                )
                break

            self._log.debug(
                f"Extension '{name}' is still '{provisioning_state}'."
                f" Waiting {interval} seconds..."
            )
            time.sleep(interval)
        if timeout < timer.elapsed():
            raise LisaTimeoutException(
                f"Azure operation failed: timeout after {timeout} seconds."
            )

        result = operations.result()
        result_dict = result.as_dict() if result else None
        if result_dict:
            result_dict["provisioning_state"] = provisioning_state

        return result_dict

    def delete(
        self,
        name: str = "",
        timeout: int = 60 * 25,
        ignore_not_found: bool = False,
    ) -> bool:
        platform: AzurePlatform = self._platform  # type: ignore
        compute_client = get_compute_client(platform)
        self._log.debug(f"uninstall extension: {name}")
        try:
            operation = compute_client.virtual_machine_extensions.begin_delete(
                resource_group_name=self._resource_group_name,
                vm_name=self._vm_name,
                vm_extension_name=name,
            )
            # no return for this operation
            wait_operation(operation, timeout)
            return True
        except HttpResponseError as e:
            error_message = str(e)
            if "was not found" in error_message:
                if ignore_not_found:
                    self._log.info(
                        f"Extension '{name}' not installed, ignoring deletion."
                    )
                    return False
                else:
                    raise LisaException(
                        f"Extension '{name}' not found. Cannot delete "
                        "non-existent extension."
                    ) from e
            else:
                raise LisaException(
                    "Unexpected error occurred while deleting extension "
                    f"'{name}': {error_message}"
                ) from e

    def list_all(self) -> Any:
        platform: AzurePlatform = self._platform  # type: ignore
        compute_client = get_compute_client(platform)
        self._log.debug(f"list all extensions in rg: {self._resource_group_name}")

        return_list = compute_client.virtual_machine_extensions.list(
            resource_group_name=self._resource_group_name,
            vm_name=self._vm_name,
        )
        return return_list.value

    def check_exist(self, name: str) -> bool:
        platform: AzurePlatform = self._platform  # type: ignore
        compute_client = get_compute_client(platform)
        try:
            compute_client.virtual_machine_extensions.get(
                resource_group_name=self._resource_group_name,
                vm_name=self._vm_name,
                vm_extension_name=name,
            )
            self._log.debug(f"the extension {name} has been installed")
            return True
        except Exception as ex:
            if find_patterns_in_lines(str(ex), [self.RESOURCE_NOT_FOUND]):
                self._log.debug(f"not found the extension {name}")
                return False
            else:
                raise ex

    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        super()._initialize(*args, **kwargs)
        self._initialize_information(self._node)

        node_runbook = self._node.capability.get_extended_runbook(
            AzureNodeSchema, AZURE
        )
        self._location = node_runbook.location
        # Waagent is a Linux-only tool; skip on Windows nodes since the Windows
        # guest agent enables extensions by default and exposes no equivalent CLI.
        if hasattr(self._node, "os") and self._node.os.is_posix:
            self._node.tools[Waagent].enable_configuration("Extensions.Enabled")


@dataclass_json()
@dataclass()
class HyperVGenerationSettings(schema.FeatureSettings):
    type: str = "HyperVGeneration"
    # Hyper-V Generation capabilities of the VM
    gen: Optional[Union[search_space.SetSpace[int], int]] = field(  # type: ignore
        default_factory=partial(
            search_space.SetSpace,
            items=[1, 2],
        ),
        metadata=field_metadata(
            decoder=partial(search_space.decode_set_space_by_type, base_type=int)
        ),
    )

    def __eq__(self, o: object) -> bool:
        if not super().__eq__(o):
            return False

        assert isinstance(o, HyperVGenerationSettings), f"actual: {type(o)}"
        return self.type == o.type and self.gen == o.gen

    def __repr__(self) -> str:
        return f"gen:{self.gen}"

    def __str__(self) -> str:
        return self.__repr__()

    def __hash__(self) -> int:
        return super().__hash__()

    def _get_key(self) -> str:
        return f"{super()._get_key()}/{self.gen}"

    def check(self, capability: Any) -> search_space.ResultReason:
        assert isinstance(
            capability, HyperVGenerationSettings
        ), f"actual: {type(capability)}"
        result = super().check(capability)

        result.merge(
            search_space.check_setspace(self.gen, capability.gen),
            "vhd generation",
        )

        return result

    def _call_requirement_method(
        self, method: RequirementMethod, capability: Any
    ) -> Any:
        assert isinstance(
            capability, HyperVGenerationSettings
        ), f"actual: {type(capability)}"

        value = HyperVGenerationSettings()
        if self.gen or capability.gen:
            value.gen = getattr(search_space, f"{method.value}_setspace_by_priority")(
                self.gen, capability.gen, [1, 2]
            )
        return value


class HyperVGeneration(AzureFeatureMixin, Feature):
    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        raw_capabilities: Any = kwargs.get("raw_capabilities")

        # regard missed value as both to maximize the test scope.
        value: str = raw_capabilities.get("HyperVGenerations", "V1,V2")
        versions = value.split(",")
        gens: List[int] = []
        if "V1" in versions:
            gens.append(1)
        if "V2" in versions:
            gens.append(2)

        settings = HyperVGenerationSettings(gen=search_space.SetSpace(items=gens))

        return settings

    @classmethod
    def create_image_requirement(
        cls, image: schema.ImageSchema
    ) -> Optional[schema.FeatureSettings]:
        assert isinstance(image, AzureImageSchema), f"actual: {type(image)}"
        return HyperVGenerationSettings(gen=image.hyperv_generation)

    @classmethod
    def settings_type(cls) -> Type[schema.FeatureSettings]:
        return HyperVGenerationSettings

    @classmethod
    def can_disable(cls) -> bool:
        return True

    def enabled(self) -> bool:
        return True


@dataclass_json()
@dataclass()
class ArchitectureSettings(schema.FeatureSettings):
    type: str = "Architecture"
    # Architecture in hyper-v
    arch: Union[
        schema.ArchitectureType, search_space.SetSpace[schema.ArchitectureType]
    ] = field(  # type: ignore
        default_factory=partial(
            search_space.SetSpace,
            items=[schema.ArchitectureType.x64, schema.ArchitectureType.Arm64],
        ),
        metadata=field_metadata(
            decoder=partial(
                search_space.decode_nullable_set_space,
                base_type=schema.ArchitectureType,
                default_values=[
                    schema.ArchitectureType.x64,
                    schema.ArchitectureType.Arm64,
                ],
            )
        ),
    )

    def __eq__(self, o: object) -> bool:
        if not super().__eq__(o):
            return False

        assert isinstance(o, ArchitectureSettings), f"actual: {type(o)}"
        return self.type == o.type and self.arch == o.arch

    def __repr__(self) -> str:
        return f"arch:{self.arch}"

    def __str__(self) -> str:
        return self.__repr__()

    def __hash__(self) -> int:
        return super().__hash__()

    def _get_key(self) -> str:
        return f"{super()._get_key()}/{self.arch}"

    def check(self, capability: Any) -> search_space.ResultReason:
        assert isinstance(
            capability, ArchitectureSettings
        ), f"actual: {type(capability)}"
        result = super().check(capability)
        result.merge(
            search_space.check_setspace(self.arch, capability.arch),
            "architecture type",
        )

        return result

    def _call_requirement_method(
        self, method: RequirementMethod, capability: Any
    ) -> Any:
        assert isinstance(
            capability, ArchitectureSettings
        ), f"actual: {type(capability)}"

        value = ArchitectureSettings()
        value.arch = getattr(search_space, f"{method.value}_setspace_by_priority")(
            self.arch,
            capability.arch,
            [schema.ArchitectureType.x64, schema.ArchitectureType.Arm64],
        )
        return value


class Architecture(AzureFeatureMixin, Feature):
    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        raw_capabilities: Any = kwargs.get("raw_capabilities")
        return ArchitectureSettings(
            arch=raw_capabilities.get("CpuArchitectureType", "x64")
        )

    @classmethod
    def create_image_requirement(
        cls, image: schema.ImageSchema
    ) -> Optional[schema.FeatureSettings]:
        assert isinstance(image, AzureImageSchema), f"actual: {type(image)}"
        if image.architecture:
            return ArchitectureSettings(arch=image.architecture)
        return None

    @classmethod
    def settings_type(cls) -> Type[schema.FeatureSettings]:
        return ArchitectureSettings

    @classmethod
    def can_disable(cls) -> bool:
        return True

    def enabled(self) -> bool:
        return True


class IaaS(AzureFeatureMixin, Feature):
    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        raw_capabilities: Any = kwargs.get("raw_capabilities")
        deployment_types = raw_capabilities.get("VMDeploymentTypes", None)
        if deployment_types and "IaaS" in deployment_types:
            return schema.FeatureSettings.create(cls.name())

        return None


class PasswordExtension(AzureFeatureMixin, features.PasswordExtension):
    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        return schema.FeatureSettings.create(cls.name())

    def reset_password(self, username: str, password: str) -> None:
        # This uses the VMAccessForLinux extension to reset the credentials for an
        # existing user or create a new user with sudo privileges.
        # https://learn.microsoft.com/en-us/azure/virtual-machines/extensions/vmaccess
        reset_user_password = {"username": username, "password": password}
        extension = self._node.features[AzureExtension]
        result = extension.create_or_update(
            name="VMAccessForLinux",
            publisher="Microsoft.OSTCExtensions",
            type_="VMAccessForLinux",
            type_handler_version="1.5",
            auto_upgrade_minor_version=True,
            protected_settings=reset_user_password,
        )
        assert_that(result["provisioning_state"]).described_as(
            "Expected the extension to succeed"
        ).is_equal_to("Succeeded")


class FileShareProtocol(str, Enum):
    """Azure Files protocol options."""

    SMB = "SMB"
    NFS = "NFS"


class FileShareAuthMode(str, Enum):
    """
    Azure Files authentication modes.

    For SMB:
        - SHARED_KEY: Traditional storage account key (credential file required)
        - MANAGED_IDENTITY: Azure AD with managed identity (no credential file)
        - KERBEROS: On-premises AD DS or Azure AD DS (Kerberos tickets)

    For NFS:
        - NETWORK: IP-based network authentication (no credentials)
    """

    SHARED_KEY = "shared_key"  # SMB: Traditional credential file
    MANAGED_IDENTITY = "managed_identity"  # SMB: Azure AD (future)
    KERBEROS = "kerberos"  # SMB: AD DS integration (future)
    NETWORK = "network"  # NFS: IP-based auth (default for NFS)


class NfsSecurityMode(str, Enum):
    """
    NFS security modes for mount options (sec= parameter).

    Current Azure Files NFS supports sys only. Future encryption-in-transit
    will add Kerberos-based options.
    """

    SYS = "sys"  # AUTH_SYS: No encryption (current default)
    # Future encryption-in-transit options:
    # KRB5 = "krb5"      # Kerberos authentication only
    # KRB5I = "krb5i"    # + integrity checking
    # KRB5P = "krb5p"    # + privacy (encryption)


class FileShareConnectivity(str, Enum):
    """Azure Files connectivity options."""

    PUBLIC = "public"  # Public endpoint (SMB only)
    PRIVATE_ENDPOINT = "private_endpoint"  # Private endpoint (SMB and NFS)
    SERVICE_ENDPOINT = "service_endpoint"  # Service endpoint (NFS only)


class AzureFileShare(AzureFeatureMixin, Feature):
    """
    Azure File Share feature for LISA test automation.

    Manages Azure SMB and NFS file shares with support for:
    - Per-share protocol selection via create_share() or create_file_share()
    - Authentication mode selection (SHARED_KEY, future: MANAGED_IDENTITY, KERBEROS)
    - Storage account reuse across test runs (keep_environment scenarios)
    - Private endpoint management for secure connectivity
    - Automatic cleanup with proper lifecycle management

    Protocol Support:
        - SMB (default): Uses CIFS mount
          - SHARED_KEY: Credential file required (current)
          - MANAGED_IDENTITY: Azure AD auth, no credential file (future)
          - KERBEROS: AD DS integration (future)
        - NFS: Uses NFSv4.1, NETWORK auth (IP-based), requires Premium tier
          - Future: Encryption-in-transit via NfsSecurityMode

    Resource Naming Conventions:
        - Storage accounts: lisafs<random10chars> (neutral prefix for mixed protocols)
        - Private endpoints: <storageaccountname>-file-pe
        - Credential files: /etc/smbcredentials/<storageaccountname>.cred (SMB only)

    Reuse Behavior:
        When a VM is reused (deploy:false, keep_environment:always), existing
        LISA-created storage accounts are detected by prefix and reused.

    Cleanup Behavior:
        - File shares: Always deleted (test-specific)
        - Storage accounts: Deleted only if LISA created them
        - Private endpoints: Deleted only if created by LISA
        - Pre-existing resources are never deleted (user-managed)

    Attributes:
        _protocol: FileShareProtocol (SMB or NFS)
        _auth_mode: FileShareAuthMode (SHARED_KEY, MANAGED_IDENTITY, etc.)
        _connectivity: FileShareConnectivity (PUBLIC, PRIVATE_ENDPOINT, etc.)
        _storage_account_name: Name of the storage account
        _storage_account_reused: True if using pre-existing storage account
        _private_endpoint_created_by_lisa: True if PE was created by this run
        _private_endpoint_name: Unique name for the private endpoint
        _credential_file: Path to SMB credentials file (empty for NFS/managed identity)
        _file_share_names: List of file share names created/managed
        _fstab_info: Mount options string for fstab entries
    """

    # Naming pattern constants for LISA-managed Azure resources
    # Use neutral prefix 'lisafs' to support mixed SMB+NFS on same storage account
    STORAGE_ACCOUNT_PREFIX = "lisafs"
    PRIVATE_ENDPOINT_SUFFIX = "-file-pe"
    CREDENTIAL_DIR = "/etc/smbcredentials"

    # Instance attribute type annotations (initialized in _initialize methods)
    _storage_account_name: str
    _storage_account_reused: bool
    _file_share_names: List[str]
    _private_endpoint_created_by_lisa: bool
    _private_endpoint_name: str
    _credential_file: str
    _fstab_info_smb: str
    _fstab_info_nfs: str
    _file_share_protocols: Dict[str, FileShareProtocol]
    _connectivity: FileShareConnectivity
    _auth_mode: FileShareAuthMode

    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        return schema.FeatureSettings.create(cls.name())

    @property
    def credential_file(self) -> str:
        """Return the path to the credential file for this file share."""
        return self._credential_file

    @property
    def storage_account_name(self) -> str:
        """Return the storage account name."""
        return self._storage_account_name

    @property
    def file_share_name(self) -> str:
        """Return the first file share name (for backward compatibility)."""
        if hasattr(self, "_file_share_names") and self._file_share_names:
            return self._file_share_names[0]
        return ""

    def get_smb_version(self) -> str:
        if self._node.tools[KernelConfig].is_enabled("CONFIG_CIFS_SMB311"):
            version = "3.1.1"
        else:
            version = "3.0"
        return version

    def _find_or_generate_storage_account_name(
        self, prefix: str, exact_name: str = ""
    ) -> Tuple[str, bool]:
        """
        Find an existing LISA-created storage account or generate a new name.

        When exact_name is given, only that account is considered a reuse
        candidate (so cleanup deletes it only if LISA created it). Otherwise
        any account matching the prefix is reused, else a new name is generated.

        Args:
            prefix: Storage account name prefix (e.g., 'lisafs')
            exact_name: Specific account name requested by the user

        Returns:
            Tuple of (storage_account_name, was_reused)
        """
        platform: AzurePlatform = self._platform  # type: ignore
        storage_client = get_storage_client(
            platform.credential, platform.subscription_id, platform.cloud
        )
        storage_accounts = storage_client.storage_accounts.list_by_resource_group(
            self._resource_group_name
        )

        for account in storage_accounts:
            # Exact name wins when a specific account was requested; otherwise
            # reuse any LISA-created account matching the prefix.
            if exact_name and account.name == exact_name:
                self._log.debug(f"Reusing existing storage account: {account.name}")
                return (account.name, True)
            if not exact_name and account.name.startswith(prefix):
                self._log.debug(f"Reusing existing storage account: {account.name}")
                return (account.name, True)

        if exact_name:
            # Requested account doesn't exist yet; LISA will create it.
            self._log.debug(f"Will create storage account: {exact_name}")
            return (exact_name, False)
        # No existing account found, generate new name
        random_str = generate_random_chars(string.ascii_lowercase + string.digits, 10)
        new_name = f"{prefix}{random_str}"
        self._log.debug(f"Will create new storage account: {new_name}")
        return (new_name, False)

    def set_storage_account_name(self, name: str) -> None:
        """Reuse a user-specified storage account, resolving the reuse flag by
        checking whether it already exists."""
        (
            self._storage_account_name,
            self._storage_account_reused,
        ) = self._find_or_generate_storage_account_name(
            self.STORAGE_ACCOUNT_PREFIX, exact_name=name
        )
        # Names derived from the account must follow the override.
        self._private_endpoint_name = (
            f"{self._storage_account_name}{self.PRIVATE_ENDPOINT_SUFFIX}"
        )
        self._credential_file = (
            f"{self.CREDENTIAL_DIR}/{self._storage_account_name}.cred"
        )

    def _setup_private_endpoint(self, location: str) -> None:
        """
        Create private endpoint and DNS infrastructure for file share.

        Creates:
        - Private endpoint for the storage account
        - Private DNS zone (privatelink.file.core.windows.net)
        - DNS record set with the private IP
        - Virtual network link for DNS resolution
        - Private DNS zone group

        Args:
            location: Azure region for the private endpoint
        """
        platform: AzurePlatform = self._platform  # type: ignore
        resource_group_name = self._resource_group_name

        storage_account_resource_id = (
            f"/subscriptions/{platform.subscription_id}/resourceGroups/"
            f"{resource_group_name}/providers/Microsoft.Storage/storageAccounts"
            f"/{self._storage_account_name}"
        )

        # Get vnet and subnet id
        virtual_networks_dict: Dict[str, List[str]] = get_virtual_networks(
            platform, resource_group_name
        )
        virtual_networks_id = ""
        subnet_id = ""
        for vnet_id, subnet_ids in virtual_networks_dict.items():
            virtual_networks_id = vnet_id
            subnet_id = subnet_ids[0]
            break

        # Create private endpoint - returns (ip, was_created)
        (
            ipv4_address,
            self._private_endpoint_created_by_lisa,
        ) = create_update_private_endpoints(
            platform,
            resource_group_name,
            location,
            subnet_id,
            storage_account_resource_id,
            ["file"],
            self._log,
            private_endpoint_name=self._private_endpoint_name,
        )

        # Create private DNS zone
        private_dns_zone_id = create_update_private_zones(
            platform, resource_group_name, self._log
        )

        # Create DNS record set
        create_update_record_sets(
            platform, resource_group_name, str(ipv4_address), self._log
        )

        # Create virtual network links for the private zone
        create_update_virtual_network_links(
            platform, resource_group_name, virtual_networks_id, self._log
        )

        # Create private DNS zone groups
        create_update_private_dns_zone_groups(
            platform=platform,
            resource_group_name=resource_group_name,
            private_dns_zone_id=str(private_dns_zone_id),
            log=self._log,
            private_endpoint_name=self._private_endpoint_name,
        )

    def create_share(
        self,
        protocol: FileShareProtocol = FileShareProtocol.SMB,
        quota_in_gb: int = 100,
        connectivity: Optional[FileShareConnectivity] = None,
    ) -> None:
        """
        Create a single file share with the specified protocol.

        This is a simplified method for creating one share. For creating multiple
        shares (potentially with different protocols), use create_file_share().

        Storage Account Configuration:
        - NFS: Premium_LRS, FileStorage, HTTPS disabled, private endpoint required
        - SMB: Standard_LRS, StorageV2, HTTPS enabled

        Args:
            protocol: FileShareProtocol.SMB (default) or FileShareProtocol.NFS
            quota_in_gb: Share quota in GB (default 100)
            connectivity: Optional connectivity mode. If not specified:
                          - SMB defaults to PUBLIC
                          - NFS defaults to PRIVATE_ENDPOINT (required)

        Raises:
            LisaException: If NFS is requested with PUBLIC connectivity
        """
        # Determine connectivity - NFS requires private endpoint
        if connectivity is None:
            if protocol == FileShareProtocol.NFS:
                connectivity = FileShareConnectivity.PRIVATE_ENDPOINT
            else:
                connectivity = FileShareConnectivity.PUBLIC

        # Validate connectivity for protocol
        if protocol == FileShareProtocol.NFS:
            if connectivity == FileShareConnectivity.PUBLIC:
                raise LisaException(
                    "NFS protocol does not support public endpoints. "
                    "Use PRIVATE_ENDPOINT or SERVICE_ENDPOINT."
                )

        self._connectivity = connectivity

        # Common setup - single entry point
        platform: AzurePlatform = self._platform  # type: ignore
        node_context = self._node.capability.get_extended_runbook(AzureNodeSchema)
        location = node_context.location
        resource_group_name = self._resource_group_name

        random_str = generate_random_chars(string.ascii_lowercase + string.digits, 10)
        share_name = f"lisa{random_str}fs"
        self._file_share_names = [share_name]
        self._file_share_protocols[share_name] = protocol

        # Determine protocol-specific parameters
        is_nfs = protocol == FileShareProtocol.NFS

        if is_nfs:
            # NFS requires Premium tier, FileStorage kind, HTTPS disabled
            sku = "Premium_LRS"
            kind = "FileStorage"
            enable_https = False
            # NFS uses network-based auth; disable shared key access entirely
            allow_shared_key = False
            protocols_str = "NFS"
        else:
            # SMB storage configuration
            sku = "Standard_LRS"
            kind = "StorageV2"
            enable_https = True
            # SMB: Allow shared key based on auth mode
            allow_shared_key = self._auth_mode == FileShareAuthMode.SHARED_KEY
            protocols_str = "SMB"

        # Create storage account - unified call with protocol-specific params
        check_or_create_storage_account(
            credential=platform.credential,
            subscription_id=platform.subscription_id,
            cloud=platform.cloud,
            account_name=self._storage_account_name,
            resource_group_name=resource_group_name,
            location=location,
            log=self._log,
            sku=sku,
            kind=kind,
            enable_https_traffic_only=enable_https,
            allow_shared_key_access=allow_shared_key,
        )

        # Create file share - unified call with protocol-specific params
        get_or_create_file_share(
            credential=platform.credential,
            subscription_id=platform.subscription_id,
            cloud=platform.cloud,
            account_name=self._storage_account_name,
            file_share_name=share_name,
            resource_group_name=resource_group_name,
            protocols=protocols_str,
            log=self._log,
            quota_in_gb=quota_in_gb,
        )

        # Create private endpoint if required - common exit point
        if self._connectivity == FileShareConnectivity.PRIVATE_ENDPOINT:
            self._setup_private_endpoint(location)

    def delete_share(self) -> None:
        """
        Delete the file share and associated resources.

        Cleans up private endpoint resources only if LISA created them.
        Uses tracked protocol per share for proper cleanup.
        """
        platform: AzurePlatform = self._platform  # type: ignore
        resource_group_name = self._resource_group_name

        # Clean up private endpoint resources only if LISA created them
        # This preserves pre-existing private endpoints that were reused
        if (
            self._connectivity == FileShareConnectivity.PRIVATE_ENDPOINT
            and self._private_endpoint_created_by_lisa
        ):
            delete_private_dns_zone_groups(
                platform,
                resource_group_name,
                self._log,
                private_endpoint_name=self._private_endpoint_name,
            )
            delete_virtual_network_links(platform, resource_group_name, self._log)
            delete_record_sets(platform, resource_group_name, self._log)
            delete_private_zones(platform, resource_group_name, self._log)
            delete_private_endpoints(
                platform,
                resource_group_name,
                self._log,
                private_endpoint_name=self._private_endpoint_name,
            )

        # Delete file share(s) - use tracked protocol per share
        for share_name in self._file_share_names:
            share_protocol = self._file_share_protocols.get(
                share_name, FileShareProtocol.SMB
            )
            protocols_str = "NFS" if share_protocol == FileShareProtocol.NFS else "SMB"
            delete_file_share(
                platform.credential,
                platform.subscription_id,
                platform.cloud,
                self._storage_account_name,
                share_name,
                resource_group_name,
                self._log,
                protocols=protocols_str,
            )

        # Delete storage account if not reused
        if not self._storage_account_reused:
            delete_storage_account(
                platform.credential,
                platform.subscription_id,
                platform.cloud,
                self._storage_account_name,
                resource_group_name,
                self._log,
            )

    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        super()._initialize(*args, **kwargs)
        self._initialize_information(self._node)
        # Track created file shares and their protocols for cleanup
        # Format: {"share_name": FileShareProtocol.SMB or .NFS}
        self._file_share_protocols: Dict[str, FileShareProtocol] = {}
        # Connectivity mode (set by create_file_share based on protocol requirements)
        self._connectivity = FileShareConnectivity.PUBLIC
        # Default auth mode for SMB (changes based on protocol per share)
        self._auth_mode = FileShareAuthMode.SHARED_KEY
        self._initialize_fileshare_information()

    def _initialize_fileshare_information(self) -> None:
        """Initialize file share information with neutral defaults."""
        # Find existing or generate new storage account name
        # Using neutral prefix to support mixed SMB+NFS on same account
        (
            self._storage_account_name,
            self._storage_account_reused,
        ) = self._find_or_generate_storage_account_name(self.STORAGE_ACCOUNT_PREFIX)

        # Track created file shares for cleanup
        self._file_share_names = []

        # Track private endpoint creation state
        self._private_endpoint_created_by_lisa = False

        # Private endpoint name should be unique per storage account to avoid conflicts
        # Format: <storageaccountname>-file-pe
        self._private_endpoint_name = (
            f"{self._storage_account_name}{self.PRIVATE_ENDPOINT_SUFFIX}"
        )

        # Credential file uses storage account name to avoid conflicts
        # when VM is reused with existing file share mounts
        self._credential_file: str = (
            f"{self.CREDENTIAL_DIR}/{self._storage_account_name}.cred"
        )
        # Default fstab info for SMB - auto-mount enabled by default.
        # Use create_fileshare_folders(disable_auto_mount=True) for xfstests
        # or scenarios requiring explicit mount control.
        self._fstab_info_smb = (
            f"nofail,vers={self.get_smb_version()},"
            f"credentials={self._credential_file}"
            ",dir_mode=0777,file_mode=0777,serverino"
        )
        # NFS fstab info template - auto-mount enabled by default
        self._fstab_info_nfs = "vers=4,minorversion=1,_netdev,nofail,noauto,sec=sys"

    def create_file_share(
        self,
        file_share_names: List[str],
        environment: Environment,
        protocol: FileShareProtocol = FileShareProtocol.SMB,
        allow_shared_key_access: bool = False,
        sku: str = "Standard_LRS",
        kind: str = "StorageV2",
        enable_https_traffic_only: bool = True,
        enable_private_endpoint: bool = False,
        quota_in_gb: int = 100,
        provisioned_iops: Optional[int] = None,
        provisioned_bandwidth_mibps: Optional[int] = None,
    ) -> Dict[str, str]:
        """
        Create multiple file shares with the specified protocol.

        Args:
            file_share_names: List of share names to create
            environment: Environment object for location info
            protocol: FileShareProtocol.SMB (default) or FileShareProtocol.NFS
            allow_shared_key_access: Allow storage account key access (SMB only)
            sku: Storage SKU (NFS requires Premium_LRS)
            kind: Storage kind (NFS requires FileStorage)
            enable_https_traffic_only: Enable HTTPS (must be False for NFS)
            enable_private_endpoint: Create private endpoint
            quota_in_gb: Share quota in GB
            provisioned_iops: Optional provisioned IOPS
            provisioned_bandwidth_mibps: Optional provisioned bandwidth

        Returns:
            Dict mapping share names to their URLs
        """
        platform: AzurePlatform = self._platform  # type: ignore
        information = environment.get_information()
        resource_group_name = self._resource_group_name
        location = information["location"]
        storage_account_name = self._storage_account_name

        fs_url_dict: Dict[str, str] = {}

        check_or_create_storage_account(
            credential=platform.credential,
            subscription_id=platform.subscription_id,
            cloud=platform.cloud,
            account_name=storage_account_name,
            resource_group_name=resource_group_name,
            location=location,
            log=self._log,
            sku=sku,
            kind=kind,
            enable_https_traffic_only=enable_https_traffic_only,
            allow_shared_key_access=allow_shared_key_access,
        )
        # If enable_private_endpoint is true, SMB share endpoint
        # will dns resolve to <share>.privatelink.file.core.windows.net
        # No changes need to be done in code calling function
        # For Quota, currently all volumes will share same quota number.
        # Ensure that you use the highest value applicable for your shares
        # Reuse existing file shares if they exist, otherwise create new ones
        # Determine protocol string from passed protocol enum
        protocols_str = "NFS" if protocol == FileShareProtocol.NFS else "SMB"
        for share_name in file_share_names:
            fs_url_dict[share_name] = get_or_create_file_share(
                credential=platform.credential,
                subscription_id=platform.subscription_id,
                cloud=platform.cloud,
                account_name=storage_account_name,
                file_share_name=share_name,
                resource_group_name=resource_group_name,
                log=self._log,
                protocols=protocols_str,
                quota_in_gb=quota_in_gb,
                provisioned_iops=provisioned_iops,
                provisioned_bandwidth_mibps=provisioned_bandwidth_mibps,
            )
            # Track protocol per share for proper cleanup
            self._file_share_protocols[share_name] = protocol

        # Create file private endpoint, always after all shares have been created
        # There is a known issue in API preventing access to data plane
        # once private endpoint is created. Observed in Terraform provider as well
        if enable_private_endpoint:
            self._setup_private_endpoint(location)
            self._connectivity = FileShareConnectivity.PRIVATE_ENDPOINT

        # Track created shares for cleanup
        self._file_share_names = file_share_names

        return fs_url_dict

    def create_fileshare_folders(
        self,
        test_folders_share_dict: Dict[str, str],
        protocol: FileShareProtocol = FileShareProtocol.SMB,
        disable_auto_mount: bool = False,
    ) -> None:
        """
        Create mount point folders and configure fstab entries for file shares.

        Supports both SMB and NFS protocols based on the passed protocol parameter.
        Authentication mode determines whether credentials are needed:
        - SHARED_KEY (SMB): Creates credential file and CIFS fstab entries
        - MANAGED_IDENTITY/KERBEROS (SMB future): No credential file needed
        - NETWORK (NFS): No credentials, uses NFS fstab entries

        Args:
            test_folders_share_dict: Mapping of mount points to share URLs
                {
                    "/mnt/test": "//server/share",
                    "/mnt/scratch": "//server/share2",
                }
            protocol: FileShareProtocol.SMB (default) or FileShareProtocol.NFS
            disable_auto_mount: If True, adds 'noauto' to mount options preventing
                               automatic mounting on boot or via 'mount -a'. Set to
                               True for xfstests or scenarios requiring explicit
                               mount control. Default is False (shares mount
                               automatically).
        """
        platform: AzurePlatform = self._platform  # type: ignore

        # Build mount options dynamically based on disable_auto_mount
        auto_mount_opt = "noauto," if disable_auto_mount else ""

        # Select correct fstab template based on protocol and inject noauto if needed
        if protocol == FileShareProtocol.NFS:
            fstab_info = f"vers=4.1,_netdev,nofail,{auto_mount_opt}sec=sys"
            auth_mode = FileShareAuthMode.NETWORK
        else:
            fstab_info = (
                f"nofail,{auto_mount_opt}vers={self.get_smb_version()},"
                f"credentials={self._credential_file}"
                ",dir_mode=0777,file_mode=0777,serverino"
            )
            auth_mode = self._auth_mode

        # Only SHARED_KEY auth mode requires storage account credentials
        # NFS (NETWORK), managed identity, and Kerberos don't need shared keys
        if auth_mode == FileShareAuthMode.SHARED_KEY:
            account_credential = get_storage_credential(
                credential=platform.credential,
                subscription_id=platform.subscription_id,
                cloud=platform.cloud,
                account_name=self._storage_account_name,
                resource_group_name=self._resource_group_name,
            )
        else:
            # NFS, managed identity, Kerberos - no shared key needed
            account_credential = {}

        self._prepare_azure_file_share(
            self._node,
            account_credential,
            test_folders_share_dict,
            fstab_info,
            protocol,
        )

    def delete_azure_fileshare(self, file_share_names: List[str]) -> None:
        """
        Delete Azure file shares and optionally the storage account.

        Cleanup behavior:
        - Always deletes the specified file shares (created by LISA for this test)
        - Only deletes private endpoint resources if LISA created them
        - Storage account deletion rules:
          a) If LISA created it: Always delete (lifecycle tied to test case)
          b) If reused/pre-existing: Never delete (user-managed resource)

        Note: Pre-existing storage accounts are never deleted because they could
        be set up by end users for monitoring, audit, or debugging purposes.

        Args:
            file_share_names: List of file share names to delete
        """
        # Step 1: Delete the file shares themselves
        self._delete_file_shares(file_share_names)

        # Step 2: Clean up private endpoint resources (if LISA created them)
        self._cleanup_private_endpoint_resources()

        # Step 3: Delete storage account (if LISA created it)
        self._cleanup_storage_account()

        # Step 4: Clean up VM state (fstab entries, credential files)
        self._cleanup_vm_state(file_share_names)

    def _delete_file_shares(self, file_share_names: List[str]) -> None:
        """Delete the specified file shares from the storage account."""
        platform: AzurePlatform = self._platform  # type: ignore
        # Use tracked protocol per share for proper cleanup
        # NFS requires ARM API because allow_shared_key_access=False
        for share_name in file_share_names:
            share_protocol = self._file_share_protocols.get(
                share_name, FileShareProtocol.SMB
            )
            protocols_str = "NFS" if share_protocol == FileShareProtocol.NFS else "SMB"
            delete_file_share(
                credential=platform.credential,
                subscription_id=platform.subscription_id,
                cloud=platform.cloud,
                account_name=self._storage_account_name,
                file_share_name=share_name,
                resource_group_name=self._resource_group_name,
                log=self._log,
                protocols=protocols_str,
            )

    def _cleanup_private_endpoint_resources(self) -> None:
        """
        Clean up private endpoint and related DNS resources.

        Only cleans up if LISA created them (tracked via
        _private_endpoint_created_by_lisa flag).
        """
        platform: AzurePlatform = self._platform  # type: ignore
        if not self._private_endpoint_created_by_lisa:
            self._log.debug(
                "Private endpoint was not created by LISA, skipping cleanup"
            )
            return

        self._log.debug("Cleaning up private endpoint resources created by LISA")
        delete_private_dns_zone_groups(
            platform,
            self._resource_group_name,
            self._log,
            private_endpoint_name=self._private_endpoint_name,
        )
        delete_virtual_network_links(platform, self._resource_group_name, self._log)
        delete_record_sets(platform, self._resource_group_name, self._log)
        delete_private_zones(platform, self._resource_group_name, self._log)
        delete_private_endpoints(
            platform,
            self._resource_group_name,
            self._log,
            private_endpoint_name=self._private_endpoint_name,
        )

    def _cleanup_storage_account(self) -> None:
        """
        Delete the storage account if LISA created it.

        Pre-existing/reused storage accounts are never deleted as they
        may be user-managed for monitoring, audit, or debugging purposes.
        """
        platform: AzurePlatform = self._platform  # type: ignore
        if self._storage_account_reused:
            self._log.debug(
                f"Storage account {self._storage_account_name} was pre-existing/"
                "reused. Skipping deletion (user-managed resource)."
            )
            return

        self._log.debug(
            f"Storage account {self._storage_account_name} was created by LISA, "
            "will delete."
        )
        delete_storage_account(
            credential=platform.credential,
            subscription_id=platform.subscription_id,
            cloud=platform.cloud,
            account_name=self._storage_account_name,
            resource_group_name=self._resource_group_name,
            log=self._log,
        )

    def _cleanup_vm_state(self, file_share_names: List[str]) -> None:
        """
        Clean up VM-local state: fstab entries and credential files.

        Protocol-aware cleanup:
        - SMB/CIFS: Removes fstab entries (share name in mount source) and
          credential files. Fstab entries have format:
          //server/sharename /mount/point cifs options 0 0
        - NFS: Removes fstab entries (share name in export path). Fstab entries
          have format: server:/account/sharename /mount/point nfs options 0 0

        Both protocols' fstab entries contain the share name, so the sed
        pattern '/{share_name}/d' works for both.

        Uses sed to remove specific fstab entries rather than restoring a
        backup, which is more reliable and doesn't risk losing other changes.
        Only removes the specific credential file for this storage account
        (SMB only), preserving credentials for other mounts on reused VMs.

        Args:
            file_share_names: List of share names to remove from fstab
        """
        # Remove fstab entries for the deleted file shares
        # Works for both SMB (//server/sharename) and NFS (server:/account/sharename)
        for share_name in file_share_names:
            self._node.execute(
                f"sed -i '/{share_name}/d' /etc/fstab",
                sudo=True,
                shell=True,
            )

        # Remove credential file (SMB only - NFS doesn't use credential files)
        # Safe to call for NFS as rm -f ignores non-existent files
        self._node.execute(
            f"rm -f {self._credential_file}",
            sudo=True,
        )

    def _prepare_azure_file_share(
        self,
        node: Node,
        account_credential: Dict[str, str],
        test_folders_share_dict: Dict[str, str],
        fstab_info: str,
        protocol: FileShareProtocol = FileShareProtocol.SMB,
    ) -> None:
        """
        Prepare fstab entries for Azure file shares (SMB or NFS).

        Authentication-mode aware method that handles credential setup:
        - SHARED_KEY: Creates credential file, uses CIFS mount
        - MANAGED_IDENTITY/KERBEROS: No credential file, uses CIFS mount (future)
        - NETWORK (NFS): No credentials, uses NFS mount

        Args:
            node: Target VM node
            account_credential: Storage account credentials (empty for non-SHARED_KEY)
            test_folders_share_dict: Mapping of mount points to share URLs
            fstab_info: Mount options for fstab entry
            protocol: FileShareProtocol.SMB (default) or FileShareProtocol.NFS
        """
        # Clean up any stale fstab entries from previous test runs
        # This is critical for VM reuse scenarios
        # (deploy:false or keep_environment:always)
        # where previous tests may have left entries that weren't cleaned up.
        # Using # as sed delimiter since paths contain /
        for folder_name in test_folders_share_dict.keys():
            node.execute(
                f"sed -i '\\#{folder_name}#d' /etc/fstab",
                sudo=True,
                shell=True,
            )
        # Also clean up any stale backup files from previous tests
        node.execute("rm -f /etc/fstab.backup /etc/fstab_cifs", sudo=True)

        # Only SHARED_KEY auth mode needs credential file setup
        # Managed identity, Kerberos, and NFS (NETWORK) don't need credential files
        if self._auth_mode == FileShareAuthMode.SHARED_KEY and account_credential:
            # Create smbcredentials folder if it doesn't exist
            # Do NOT delete existing folder - may have credentials for other mounts
            folder_path = node.get_pure_path("/etc/smbcredentials")
            if not node.shell.exists(folder_path):
                node.shell.mkdir(folder_path)

            # Create credential file with storage account name
            # This avoids conflicts with other file share mounts on reused VMs
            file_path = node.get_pure_path(self._credential_file)
            # Remove existing credential file if it exists (from previous run)
            node.execute(f"rm -f {file_path}", sudo=True)
            echo = node.tools[Echo]
            username = account_credential.get("account_name", "")
            password = account_credential.get("account_key", "")
            if password:
                add_secret(password)
            echo.write_to_file(
                f"username={username}", file_path, sudo=True, append=True
            )
            echo.write_to_file(
                f"password={password}", file_path, sudo=True, append=True
            )

        echo = node.tools[Echo]
        # Create backup of original fstab before adding file share entries
        # This backup is a safety net for VM reuse scenarios only
        node.execute("cp -f /etc/fstab /etc/fstab.backup", sudo=True)

        # Determine filesystem type based on protocol
        is_nfs = protocol == FileShareProtocol.NFS
        fs_type = "nfs" if is_nfs else "cifs"

        for folder_name, share in test_folders_share_dict.items():
            node.execute(f"mkdir -p {folder_name}", sudo=True)

            if is_nfs:
                # For NFS, convert share URL from //server/share to
                # server:/account/share format
                # Input: //server.file.core.windows.net/sharename
                # Output: server.file.core.windows.net:/storageaccount/sharename
                share_parts = share.lstrip("/").split("/")
                server = share_parts[0]
                share_name = share_parts[1] if len(share_parts) > 1 else ""
                # NFS export path for Azure Files: /{storage_account}/{share_name}
                mount_source = f"{server}:/{self._storage_account_name}/{share_name}"
            else:
                # SMB uses //server/share format directly
                mount_source = share

            echo.write_to_file(
                f"{mount_source} {folder_name} {fs_type} {fstab_info}",
                node.get_pure_path("/etc/fstab"),
                sudo=True,
                append=True,
            )


class Virtualization(AzureFeatureMixin, features.Virtualization):
    """
    Azure-specific implementation of Virtualization feature.

    Automatically sets host_type to HyperV for Azure VMs since Azure
    uses Microsoft Hyper-V hypervisor technology as its underlying
    virtualization platform. Azure's hypervisor is based on Hyper-V.
    """

    @classmethod
    def create_setting(
        cls, *args: Any, **kwargs: Any
    ) -> Optional[schema.FeatureSettings]:
        """
        Create Azure virtualization settings.

        Azure VMs always run on Microsoft Hyper-V hypervisor technology,
        so we set host_type to HyperV by default. Azure's underlying
        virtualization is based on the Hyper-V hypervisor.

        Returns:
            VirtualizationSettings with host_type=HyperV
        """
        return schema.VirtualizationSettings(
            host_type=schema.VirtualizationHostType.HyperV
        )
