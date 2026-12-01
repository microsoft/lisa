# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from typing import Any
from unittest import TestCase
from unittest.mock import MagicMock, patch

from lisa import schema
from lisa.sut_orchestrator.azure.features import Disk
from lisa.util import LisaException
from lisa.util.process import ExecutableResult


class AzureScsiDiscoveryTestCase(TestCase):
    def test_hot_add_keeps_existing_device_keys(self) -> None:
        disk = Disk.__new__(Disk)
        node = MagicMock()
        disk._node = node
        node.features[Disk].get_os_disk_controller_type.return_value = (
            schema.DiskControllerType.SCSI
        )
        paths = [f"/dev/sd{c}" for c in "cdefghijklmnopqrstuvwxyz"]
        paths.extend(f"/dev/sda{c}" for c in "abcdef")
        links = [f"/dev/disk/azure/scsi1/lun{i}" for i in range(len(paths))]
        warning = (
            "/etc/sudoers.d/aad_admins:1:35: missing line terminator at end of file"
        )

        def execute(cmd: str, **kwargs: Any) -> ExecutableResult:
            path = paths[links.index(cmd.split()[-1])]
            stderr = warning if len(attached) == 30 else ""
            self.assertTrue(kwargs["sudo"])
            self.assertEqual(0, kwargs["expected_exit_code"])
            if kwargs.get("use_pty", True) and stderr:
                path = f"{stderr}\n{path}"
            return ExecutableResult(path, stderr, 0, cmd, "", 0)

        node.execute.side_effect = execute
        attached = links[:-1]
        with patch.object(disk, "_get_scsi_data_disks", return_value=attached):
            before = disk.get_luns()
            attached.append(links[-1])
            after = disk.get_luns()
            self.assertEqual(paths, disk.get_raw_data_disks())
        self.assertEqual({("/dev/sdaf", 29)}, set(after.items()) - set(before.items()))
        self.assertFalse(set(before.items()) - set(after.items()))

    def test_rejects_invalid_readlink_stdout(self) -> None:
        disk = Disk.__new__(Disk)
        node = MagicMock()
        disk._node = node
        for output in ("", "sdc", "/dev/sdc\n/dev/sdd", "sudo warning\n/dev/sdc"):
            node.execute.return_value = ExecutableResult(output, "", 0, "", "", 0)
            with self.subTest(output=output), self.assertRaises(LisaException):
                disk._resolve_scsi_disk("/dev/disk/azure/scsi1/lun0")
