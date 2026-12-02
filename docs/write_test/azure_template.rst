Azure Deployment Template
==========================

`Bicep <https://learn.microsoft.com/en-us/azure/azure-resource-manager/bicep/>`__ provides a more concise and readable way to define Azure infrastructure compared to ARM templates. However, as of now, the Azure Python SDK doesn't support direct deployment of Bicep templates. Therefore, we need to generate an ARM template from the Bicep template and deploy it using the Azure SDK.

To achieve this, follow these steps:

1. **Update Bicep Template**: Update the `arm_template.bicep` file with your desired infrastructure configuration.

2. **Generate ARM Template**: Run the following command to compile the Bicep template into an ARM template:

   .. code-block:: bash

      az bicep build -f .\arm_template.bicep --outfile .\autogen_arm_template.json

   Make sure you have the Bicep CLI installed. You can install it `here <https://learn.microsoft.com/en-us/azure/azure-resource-manager/bicep/bicep-cli>`__. Put bicepconfig.json in the same directory as the Bicep template.

These steps allow you to leverage the benefits of Bicep for defining Azure infrastructure while still utilizing the Azure Python SDK for deployment.

On Ubuntu 26.04 and later, the default Azure template uses first-boot cloud-init
to select classic sudo (``/usr/bin/sudo.ws``) when installed. This avoids the
sudo-rs warning caused by the missing final newline in the sudoers file shipped
by ``aadsshlogin`` (`Azure/azure-linux-extensions#2223
<https://github.com/Azure/azure-linux-extensions/issues/2223>`__). It does not
modify sudoers or install packages. Older Ubuntu releases and other distributions
keep their existing sudo selection. Images provisioned without cloud-init or
without an OS profile do not run this customization.
