Run tests on different platforms
================================

-  `Run on Azure <#run-on-azure>`__

   *  `Use vhd <#use-vhd>`__
   *  `Use marketplace image <#use-marketplace-image>`__
   *  `Use shared image gallery <#use-shared-image-gallery>`__
   *  `Use community gallery image <#use-community-gallery-image>`__
   *  `Use existing VMs <#use-existing-vms>`__
   *  `Set other Azure parameters <#set-other-azure-parameters>`__

-  `Run on Ready computers <#run-on-ready-computers>`__

-  `Run on iDRAC-managed Linux servers <#run-on-idrac-managed-linux-servers>`__

-  `PXE remote COM serial capture <#pxe-remote-com-serial-capture>`__

-  `Run on Linux and QEMU <#run-on-linux-and-qemu>`__

-  `OpenVMM NIC passthrough <#openvmm-nic-passthrough>`__

-  `Run on AWS <#run-on-aws>`__

-  `Run on WSL <#run-on-wsl>`__

Run on Azure
------------

VM can be deployed on Azure using images from vhd, shared image
gallery, community gallery or marketplace. If multiple types are specified, the first
non-empty type is picked in the following order :
vhd, shared image gallery, community gallery and marketplace.

Use vhd
^^^^^^^

To run using vhd, add the following to runbook :

.. code:: yaml

   platform:
   - type: azure
      ...
      requirement:
         ...
         azure:
            ...
            vhd:
               vhd_path: "<VHD URL>"
               data_vhd_paths:
                  - vhd_uri: "<DATA VHD URL 0>"
                  - vhd_uri: "<DATA VHD URL 1>"
               hyperv_generation: <1 or 2>

The ``<VHD URL>`` can either be a SAS url or a blob url. If it is a SAS url, the image is copied to the resource group: ``lisa_shared_resource``, storage
account: ``lisat{location}{subscription_id[last 8 digits]}`` and container:
``lisa-sas-copied`` in the subscription used to run LISA, which could potentially
increase the runtime. The copied VHD has to be manually deleted by the user.

If the selected VM Size's Hypervisor Generation is '2', the ``hyperv_generation``
parameter is necessary, and should be specified as 2. If ``hyperv_generation`` is
not needed, you can specify the VHD path directly as a string: ``vhd: "<VHD URL>"``.

You can attach data disks by specifying ``data_vhd_paths``. Each ``vhd_uri`` is handled
the same way as the OS VHD path (including SAS/cross-region copy behavior).

Use marketplace image
^^^^^^^^^^^^^^^^^^^^^

To run using marketplace image, add the following to runbook:

.. code:: yaml

   platform:
   - type: azure
      ...
      requirement:
         ...
         azure:
            ...
            marketplace: "<Publisher> <Offer> <Sku> <Version>"

Use shared image gallery
^^^^^^^^^^^^^^^^^^^^^^^^

To run using shared image gallery, add the following to runbook if the shared
image gallery is in the same subscription that is used to run LISA :

.. code:: yaml

   platform:
   - type: azure
      ...
      requirement:
         ...
         azure:
            ...
            shared_gallery: "<image_gallery>/<image_definition>/<image_version>"

If the shared image gallery is in a different subscription, ``subscription_id``
needs to be specified. Ensure that the credential used to run LISA has access to
the shared image gallery.

.. code:: yaml

   platform:
   - type: azure
      ...
      requirement:
         ...
         azure:
            ...
            shared_gallery: "<subscription_id>/<resource_group>/<image_gallery>/<image_definition>/<image_version>"

Use community gallery image
^^^^^^^^^^^^^^^^^^^^^^^^^^^^

To run using a community gallery image, add the following to runbook:

.. code:: yaml

   platform:
   - type: azure
      ...
      requirement:
         ...
         azure:
            ...
            community_gallery_image: "<location>/<image_gallery>/<image_definition>/<image_version>"

The ``community_gallery_image`` parameter allows you to use publicly shared
images from Azure Compute Gallery (formerly known as Shared Image Gallery).
Community gallery images are shared publicly by publishers and can be used
without needing access to a specific subscription or resource group.

The format is: ``<location>/<image_gallery>/<image_definition>/<image_version>``

Where:

* **location**: The Azure region where the community gallery is available (e.g., ``westus3``, ``eastus``)
* **image_gallery**: The name of the public gallery
* **image_definition**: The name of the image definition within the gallery
* **image_version**: The specific version of the image, or ``latest`` to use the most recent version

Examples:

.. code:: yaml

   # Using a specific version
   community_gallery_image: "westus3/ContosoImages/UbuntuServer/1.0.0"

   # Using the latest version
   community_gallery_image: "eastus/ContosoImages/UbuntuServer/latest"

The remaining steps are same as outlined in
:doc:`Getting started with Azure <quick_run>`.

Use existing VMs
^^^^^^^^^^^^^^^^

In addition to deploying a new Azure server and running tests every time, you
can use a deployed resource group or pre-existing resource group. The execution
time is much shorter than deploying a new VM, because it skips deploying VMs,
and avoiding to installing prerequisites packages for some test cases.

If the pre-existing deployment is not created by LISA, the VM names may need to
be specified in the runbook.

1. If there is no deployment to reuse, run with the variables to keep the
   environment after test passed. If there is an existing deployment, skip this
   step.

.. code:: bash

   lisa -r ./microsoft/runbook/azure.yml <other required variables, like subscription id>  -v keep_environment:always

2. Specify the resource group name, and deploy to false to reuse an environment.
   If the environment is deployed by above step, you can find the resource group
   name from the log.

.. code:: bash

   lisa -r ./microsoft/runbook/azure.yml <other required variables, like subscription id> -v deploy:false -v resource_group_name:"<resource group name>"

By default, LISA doesn't delete any resources in a user-specified resource
group. With ``deploy:true``, use ``-v keep_environment:nothing`` to also delete
the VMs (and their NICs, public IPs, disks) that LISA deployed there. The
resource group itself is kept.

Set other Azure parameters
^^^^^^^^^^^^^^^^^^^^^^^^^^

The other parameters, like location, vm size, can be specified during
deployment.

.. code:: yaml

   platform:
   - type: azure
      ...
      admin_private_key_file: "<path of private key file>"
      azure:
         virtual_network_resource_group: $(virtual_network_resource_group)
         virtual_network_name: $(virtual_network_name)
         subnet_prefix: $(subnet_prefix)
         use_public_address: "<true or false>"
         create_public_address: "<true or false>"
         use_ipv6: "<true or false>"
         enable_vm_nat: "<true or false>"
         source_address_prefixes: $(source_address_prefixes)
         resource_group_tags:
            Environment: Testing
            Project: LISA
      requirement:
         ...
         ignored_capability:
            - SerialConsole
            - Isolated_Resource
         azure:
            ...
            location: "<one or multiple locations, split by comma>"
            vm_size: "<vm size>"
            maximize_capability: "<true or false>"
            osdisk_size_in_gb: <disk size in gb>
            enable_windows_recovery: false

* **enable_windows_recovery**. Optional per-node Azure setting, defaulting to
  ``false``. Windows recovery is enabled only when this setting is ``true`` and
  the node's resolved ``is_linux`` value is ``false``. The VM deployment then
  includes ``properties.recoveryProfile.enableWindowsRecovery: true``. The
  recovery profile is completely omitted when no Windows node enables
  recovery. In a deployment containing recovery-enabled Windows nodes,
  other nodes receive a ``null`` recovery profile and recovery stays disabled.
  The generated template keeps VM properties as JSON objects so existing
  features, including hibernation, can update them without changes.

  VM resources use Compute API version ``2026-04-01``, including nodes where
  Windows recovery is disabled. Enabling Windows recovery also requires the
  subscription feature ``Microsoft.Compute/WindowsRecovery`` to be
  ``Registered``. LISA checks this prerequisite only for Windows nodes with
  recovery enabled and reports an error if it is not ready. It does not
  automatically register the subscription feature. The identity running LISA
  must have permission to read the subscription feature registration state.

  An administrator can request registration with:

  .. code:: powershell

     az feature register --namespace Microsoft.Compute --name WindowsRecovery --subscription <subscription-id>

  Wait until the feature state is ``Registered`` before retrying deployment.

  Example for a Windows node:

  .. code:: yaml

     azure:
       is_linux: false
       enable_windows_recovery: true

* **admin_private_key_file**: This step is optional. If not provided, LISA will generate a new key pair for you,
  which can be found in the log folder. LISA connects to the Azure test VM via SSH using key authentication. Before running the test, ensure you have a key pair
  (both public and private keys). If you already have one, you can skip this step. Otherwise, generate a new key pair using the command below:

  .. code:: bash

     ssh-keygen

.. warning::

   Do not use a passphrase to protect your key, as LISA does not support it.

* **virtual_network_resource_group**. Specify if an existing virtual network
  should be used. If `virtual_network_resource_group` is not provided, a virtual
  network will be created in the default resource group. If
  `virtual_network_resource_group` is provided, an existing virtual network will
  be used.
* **virtual_network_name**. Specify the desired virtual network name.  If
  `virtual_network_resource_group` is not provided, a virtual network will be
  created and the resulting virtual network name will be
  `<virtual_network_name>`.  If `virtual_network_resource_group` is provided,
  an existing virtual network, with the name equal to `virtual_network_name`,
  will be used.
* **subnet_prefix**. Specify the desired subnet prefix.  If
  `virtual_network_resource_group` is not provided, a virtual network and
  subnet will be created and the resulting subnets will look like
  `<subnet_profile>0`, `<subnet_profile>1`, and so on.  If
  `virtual_network_resource_group` is provided, an existing virtual network and
  subnet, with the name equal to `subnet_prefix`, will be used.
* **use_public_address**. True means to connect to the Azure VMs with their
  public IP addresses.  False means to connect with the private IP addresses.
  If not provided, the connections will default to using the public IP
  addresses.
* **create_public_address**. True means to create a public IP address for the
  Azure VMs. False means not to create a public IP address.  If not provided,
  the connections will default to create a public IP address. It only can be used when use_public_address is set to false.
  When enable_vm_nat is set to true, the VM can access the internet even without a public IP address.
  If enable_vm_nat is set to false, the VM cannot access the internet without a public IP address.
* **use_ipv6**. When use_ipv6 is set to true, LISA uses IPv6 to connect VMs and
  the platform may enable IPv6 connections during creating VMs.
  The default value is `false`, it means IPv4 only.
* **enable_vm_nat**. When enable_vm_nat is set to true, the DefaultOutboundAccess
  property of the subnet will be set to "True". This allows the VMs in the
  subnet to access the internet. The default value is `false`, it means that
  the DefaultOutboundAccess property of the subnet will be set to "False".
  This means that the VMs in the subnet cannot access the internet.
* **source_address_prefixes**. Specify source IP address ranges that are
  allowed to access the VMs through network security group rules. If not
  provided, your current public IP address will be automatically detected and
  used. You can specify multiple IP ranges using either comma-separated string
  format or YAML list format. Examples:

  .. code:: bash

     # Single IP range (string format)
     lisa -r ./microsoft/runbook/azure.yml -v "source_address_prefixes:192.168.1.0/24"

     # Multiple IP ranges (comma-separated string format)
     lisa -r ./microsoft/runbook/azure.yml -v "source_address_prefixes:192.168.1.0/24,10.0.0.0/8"

     # List format
     lisa -r ./microsoft/runbook/azure.yml -v "source_address_prefixes:['192.168.1.0/24','10.0.0.0/8']"
* **resource_group_tags**. Specify tags to apply to resource groups created by LISA
  as key-value pairs. Tags help organize and categorize Azure resources for tracking,
  cost management, and governance. If not provided, no tags will be applied to the
  resource groups.

  Example:

  .. code:: yaml

     azure:
       resource_group_tags:
         Environment: Testing
         Project: LISA

* **ignored_capability**. Specify feature names which will be ignored in
  test requirement. You can find the feature name from its name method in source code.
  For example, IsolatedResource feature's name defined in ``lisa/features/isolated_resource.py`` as below:

   .. code:: python

             @classmethod
             def name(cls) -> str:
               return FEATURE_NAME_ISOLATED_RESOURCE

  Then, you can add ``isolated_resource`` to ``ignored_capability``.
* **location**. Specify which locations is used to deploy VMs. It can be one or
  multiple locations. For example, westus3 or westus3,eastus. If multiple
  locations are specified, it means each environment deploys VMs in one of
  location. To test multiple locations together, the :ref:`combinator
  <combinator>` is needed.
* **vm_size**. Specify which vm_size is used to deploy.
* **maximize_capability**. True means to ignore test requirement, and try best to
  run all test cases. Notice, there are some features are conflict by natural,
  so some test cases may not be picked up. This setting is useful to force run
  perf tests on not designed VM sizes.
* **osdisk_size_in_gb** is used to specify the size of the OS disk. If the specified
  size is smaller than the default size, the default size will be used.
  For range of disk size `refer <https://learn.microsoft.com/en-us/azure/virtual-machines/linux/expand-disks?tabs=ubuntu>`__

Run on Ready computers
----------------------

If you have prepared a Linux computer for testing, please run LISA with
``ready`` runbook:

1. Get the IP address of your computer for testing.

2. Get the SSH public/private key pair which can access this computer.

3. Run LISA with parameters below:

   .. code:: bash

      lisa -r ./microsoft/runbook/ready.yml -v public_address:<public address> -v "user_name:<user name>" -v "admin_private_key_file:<private key file>"

The advantage is it's not related to any infra. The shortage is that,
some test cases won't run in Ready platform, for example, test cases
cannot get serial log from a VM directly.

``ready`` runbook also supports tests which require multiple computers (for
example, networking testing); and, it supports password authentication too.
Learn more from :doc:`runbook reference <runbook>`.

For a comprehensive introduction to LISA supported test parameters and runbook
schema, please read :doc:`command-line reference <command_line>` and
:doc:`runbook reference <runbook>`.

Run on iDRAC-managed Linux servers
----------------------------------

For unattended ISO installations that reformat the Linux root filesystem,
use the ``ssh_fresh_install`` readiness checker instead of ``ssh``. SSH
connectivity alone does not prove that the ISO booted: the server may have
returned to its previous installation.

The checker reads the existing root filesystem UUID before deployment, using
``sudo -n findmnt --noheadings --output UUID --target /`` over SSH. It refuses
deployment if this identity cannot be established. After deployment, a
different root UUID is required before LISA initializes the test node or
runs test cases. Reconnecting to the original root filesystem fails
readiness immediately.

For example:

.. code:: yaml

   platform:
     - type: baremetal
       baremetal:
         cluster:
           - type: idrac
             address: $(idrac_address)
             username: $(idrac_username)
             password: $(idrac_password)
             ready_checker:
               type: ssh_fresh_install
               timeout: 2700
             client:
               - connection:
                   address: $(server_address)
                   username: $(server_username)
                   password: $(server_password)
                 iso_http_url: $(iso_url)
       requirement:
         node_count: 1

Set the readiness timeout to cover firmware startup, installation, and the
first installed-OS boot. The example allows 45 minutes for each readiness
attempt. The pre-install and installed systems must both support the UUID
command and the configured SSH credentials.

On failed readiness, iDRAC recovery resets the management controller and
retries the complete ISO deployment once, retaining the original UUID as
the baseline. A second readiness failure prevents test execution. Controller
and virtual-media errors are also fatal after their bounded recovery attempts.
Deployment and controller reset are refused when controller jobs are active,
scheduled, or cannot be verified; LISA does not cancel those jobs.

This checker is not suitable for blank or initially unreachable servers, or
images that preserve the root UUID. Use the existing ``ssh`` checker for
workflows that require only SSH readiness; it does not verify reinstallation.

PXE remote COM serial capture
-----------------------------

For a baremetal PXE cluster, ``serial_console.remote_com.preserve_raw_output``
defaults to ``false``, keeping the existing command decoding and line-based
logging behavior. Enable it for firmware that emits arbitrary bytes:

.. code:: yaml

   serial_console:
     type: remote_com
     remote_com:
       preserve_raw_output: true
       connection:
         address: "<serial server>"
         username: "<username>"
         password: "<password>"

Raw capture uses Latin-1 for reversible byte transport and bypasses line-based
logging for stdout and stderr. Saved console logs retain their original bytes,
including CRLF line endings; panic detection normalizes only its matching text.
In raw mode, the initial newline probe is non-fatal because firmware may emit
CR-only or unterminated output. Explicit COM connection errors remain fatal.

For PXE power control, ``start_stop.Ip9285.use_p6_api`` defaults to ``false``,
preserving the legacy ``cmd=setpower+<port>=<state>`` format. Enable it for
devices using the P6 HTTP API, which expects
``cmd=setpower+p6<port>=<state>`` (for example, ``cmd=setpower+p61=0`` turns
outlet 1 off). Both formats use ``1`` for on and ``0`` for off.

Run on Linux and QEMU
---------------------

You can run the tests on Linux machine that has QEMU and KVM installed.

.. note::

   For libvirt guests, set ``capture_boot_time: true`` on the ``qemu`` or
   ``cloud-hypervisor`` platform entry to collect timings using
   ``systemd-analyze time``. This defaults to ``false`` and is applied before
   the guest's first initialization, including initialization during cloud-init
   setup. The message's ``provision_time`` is the elapsed time in seconds to
   create the environment's guest domains, before guest metadata collection.
   Collection emits a ``ProvisionBootTime`` message; saving it to a database
   requires an enabled notifier that handles that message.

Currently, only the `CBL-Mariner <https://github.com/microsoft/CBL-Mariner>`_ distro
is supported. But it should be fairly straightforward to extend support to other
distros. Also, only the the tier 0 tests are currently supported.

For CBL-Mariner:

1. Acquire a VHDX image of CBL-Mariner.

   For example, you can build your own by following the
   `VHDX and VHD images <https://github.com/microsoft/CBL-Mariner/blob/main/toolkit/docs/quick_start/quickstart.md#vhdx-and-vhd-images>`_
   build instructions.

2. Convert image from VHDX to qcow2:

   .. code:: bash

      qemu-img convert -f vhdx -O qcow2 "<vhdx file>" "<qcow2 file>"

3. Run LISA with the parameters below:

   .. code:: bash

      ./lisa.sh  -r ./microsoft/runbook/qemu/CBL-Mariner.yml -v "admin_private_key_file:<private key file>" -v "qcow2:<qcow2 file>"

OpenVMM NIC passthrough
----------------------

OpenVMM guests on the same host share a device pool. When NIC passthrough is
configured, OpenVMM enables the pool's IPv4 SSH return-route guard before devices
are detached. On a multi-NIC host, the interface owning the SSH server address
may differ from the interface carrying SSH replies. If the return route uses an
eligible passthrough NIC, LISA temporarily pins traffic to the SSH peer through
the management interface.

The temporary route remains while any passthrough NIC is allocated. Cleanup
restores the original device drivers before releasing devices and removes the
route after the last NIC is released. If driver restoration fails, the allocation
and route are retained; resolve the host connectivity or driver problem and retry
cleanup. The pool checks the actual return route before every NIC allocation,
even when a previous route still has pending cleanup, and verifies a newly
pinned route before allowing allocation.

Each pool uses a distinct route metric to identify its temporary peer routes.
Cleanup intent is recorded before adding a route, so a lost SSH acknowledgement
does not orphan a route or cause cleanup to remove an operator-owned route.
Cleanup retains failed removals for retry and tracks routes to multiple SSH peers.
If shared-pool initialization fails, OpenVMM attempts route cleanup and retains
the uninitialized pool for later cleanup or initialization retry. Retry
initialization with the same ``device_pools`` configuration.

The guard requires an IPv4 SSH session with ``SSH_CONNECTION`` available. It does
not protect IPv6 management routing.

Run on AWS
------------

Linux VM can be deployed on AWS using Amazon Machine Image (AMI) that provides
the information required to launch an instance. At current all AWS resources will
be deployed to the same configured region.

1. Configure the credentials for AWS.
   The credentials could be configured in multiple ways. Please create access keys
   for an AWS Identity and Access Management(IAM) user by following the
   `cli configuration quick start <https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-quickstart.html>`_.
   If you have the AWS CLI, then you can run "aws configure" to set up the credentials.

   Or you could add the following configurations to aws runbook:

   .. code:: yaml

      platform:
      - type: aws
         ...
         aws:
            aws_access_key_id: $(aws_access_key_id)
            aws_secret_access_key: $(aws_secret_access_key)
            aws_default_region: $(location)
         requirement:
            ...
            aws:
               ...
               marketplace: "<ami_image_id>"

2. Run LISA with the parameters below:

   .. code:: bash

      ./lisa.sh  -r ./microsoft/runbook/aws.yml -v "admin_username:<username>" -v "admin_private_key_file:<private key file>"

   Update the default user name for the AMI you use to launch the instance.
   For an Ubuntu AMI, the user name is ubuntu. Please refer to the
   `general prerequisites for connecting to the instance <https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/connection-prereqs.html>`_.

Run on WSL
------------

WSL is supported cross all platforms by the guest layer in a node. So, it can be
run with Local, Ready, Azure, AWS, BareMetal, etc. It supports below
functionalities:

* Provisioning WSL from a clean environment, or reuse existing WSL environment.
* Replace the default kernel.
* Install distro by names.
* Support kernel format as tar.xz, unzipped kernel, or a folder which contains a
  file starting with "vmlinux-".

The WSL configurations is under platform section as below.

.. code:: yaml

   platform:
   - type: ready
      guest_enabled: true # Default is false. Make sure set it to true to enable WSL.
      guests:
      - type: wsl
        reinstall: false # Default is false. Set to true to reinstall WSL every time.
        distro: # distro name in Windows store. Default is Ubuntu.
        kernel: # path to replaced kernel
        debug_console: # true or false. Default is false. Set it to true to pop up console for debugging.

If it needs to copy kernel to the Windows host, you can use the
file_uploader transformer to upload the kernel during the "environment_connected"
phase.

.. code:: yaml

   transformer:
   - type: file_uploader
     phase: environment_connected
     source: D:\temp
     destination: \temp
     files:
       - linux-5.15.123.1-microsoft-standard-WSL2.tar.xz
