# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from typing import Any
from unittest import TestCase
from unittest.mock import Mock, patch

from lisa.tools.lspci import Lspci
from lisa.util import LisaException
from lisa.util.process import ExecutableResult


class LspciTestCase(TestCase):
    _WARNING = (
        "/etc/sudoers.d/aad_admins:1:35: missing line terminator at end of file\n"
        "%aad_admins ALL=(ALL) NOPASSWD:ALL\n"
        "                                  ^\n"
    )
    _SLOTS = ("0a7f:00:02.0", "1a29:00:02.0", "b3c8:00:02.0", "c833:00:02.0")
    _IDS = "\n".join(f"{slot} 0200: 15b3:1018 (rev 80)" for slot in _SLOTS)
    _DEVICES = "\n".join(
        f'{slot} "Ethernet controller" "Mellanox Technologies" '
        '"MT27800 Family [ConnectX-5 Virtual Function]" -r80 -p00 '
        '"Mellanox Technologies" "Device 0080"'
        for slot in _SLOTS
    )

    def setUp(self) -> None:
        self.lspci = Lspci(Mock())
        self.lspci._initialize()
        self.lspci._pciids_initialized = True

    def _result(self, parameters: str, **kwargs: Any) -> ExecutableResult:
        output = self._IDS if parameters == "-nD" else self._DEVICES
        use_pty = kwargs.get("use_pty", True)
        return ExecutableResult(
            (self._WARNING if use_pty else "") + output,
            "" if use_pty else self._WARNING,
            0,
            parameters,
            "test",
            0,
        )

    def test_inventory_with_sudo_warning(self) -> None:
        with patch.object(self.lspci, "run", side_effect=self._result) as run:
            devices = self.lspci.get_devices(force_run=True)

        self.assertEqual(list(self._SLOTS), [device.slot for device in devices])
        for device in devices:
            self.assertEqual("15b3", device.vendor_id)
            self.assertEqual("1018", device.device_id)
            self.assertEqual("0200", device.controller_id)
        self.assertEqual(2, run.call_count)
        for call in run.call_args_list:
            self.assertFalse(call.kwargs["use_pty"])
            self.assertTrue(call.kwargs["sudo"])
            self.assertTrue(call.kwargs["force_run"])
            self.assertEqual(0, call.kwargs["expected_exit_code"])

    def test_cached_inventory_is_reused_and_force_run_refreshes(self) -> None:
        with patch.object(self.lspci, "run", side_effect=self._result) as run:
            initial = self.lspci.get_devices()
            self.assertIs(initial, self.lspci.get_devices())
            self.assertEqual(2, run.call_count)
            refreshed = self.lspci.get_devices(force_run=True)
            self.assertEqual(4, run.call_count)
            self.assertIsNot(initial, refreshed)
            self.assertEqual(list(self._SLOTS), [d.slot for d in refreshed])

    def test_invalid_device_output_is_not_silently_discarded(self) -> None:
        with patch.object(
            self.lspci,
            "run",
            side_effect=[
                self._result("-nD", use_pty=False),
                ExecutableResult("invalid PCI output", "", 0, "-mD", "test", 0),
            ],
        ), self.assertRaisesRegex(LisaException, "cannot find any matched pci devices"):
            self.lspci.get_devices()

    def test_command_failure_is_propagated(self) -> None:
        with patch.object(
            self.lspci, "run", side_effect=AssertionError("lspci command failed")
        ), self.assertRaisesRegex(AssertionError, "lspci command failed"):
            self.lspci.get_devices()
