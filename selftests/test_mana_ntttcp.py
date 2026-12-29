# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from typing import List, Tuple
from unittest import TestCase
from unittest.mock import MagicMock, call, patch

from lisa import RemoteNode
from lisa.microsoft.testsuites.performance.common import (
    ManaNicSettings,
    _restore_mana_nic_settings,
    _tune_mana_nic_for_ntttcp,
    perf_ntttcp,
)
from lisa.operating_system import BSD, Ubuntu
from lisa.schema import NetworkDataPath
from lisa.testsuite import TestResult
from lisa.tools import Ethtool
from lisa.util import LisaException, UnsupportedOperationException
from lisa.util.process import ExecutableResult


class ManaNtttcpTestCase(TestCase):
    def setUp(self) -> None:
        self.node = MagicMock(spec=RemoteNode)
        self.node.os = MagicMock(spec=Ubuntu)
        self.node.log = MagicMock()
        self.node.tools = MagicMock()
        self.ethtool = self.node.tools[Ethtool]
        self.ethtool.set_device_coalesce_setting.return_value = MagicMock(
            spec=ExecutableResult
        )
        self.ethtool.get_device_driver.return_value = "mana\n"
        self.channels = self.ethtool.get_device_channels_info.return_value
        self.channels.current_channels = 16
        self.channels.max_channels = 32
        self.adaptive = self.ethtool.get_device_coalesce_settings.return_value
        self.adaptive.adaptive = {"rx": True, "tx": False}
        self.saved: List[Tuple[RemoteNode, ManaNicSettings]] = []

    def test_snapshot_registered_before_mutation(self) -> None:
        def resize(nic_name: str, count: int) -> None:
            self.assertEqual(
                self.saved, [(self.node, ("eth1", 16, self.adaptive.adaptive))]
            )
            self.channels.current_channels = count
            self.adaptive.adaptive = {"rx": False, "tx": False}

        self.ethtool.change_device_channels_info.side_effect = resize
        _tune_mana_nic_for_ntttcp(self.node, "eth1", self.saved)
        self.assertEqual(self.saved[0][1], ("eth1", 16, {"rx": True, "tx": False}))

    def test_partial_tuning_failures_keep_snapshot(self) -> None:
        for stage in ("channels", "adaptive", "readback"):
            with self.subTest(stage=stage):
                self.setUp()
                error = LisaException("tuning failed")
                if stage == "channels":
                    self.ethtool.change_device_channels_info.side_effect = error
                elif stage == "adaptive":
                    self.ethtool.set_device_coalesce_setting.side_effect = error
                else:
                    self.ethtool.get_device_channels_info.side_effect = [
                        self.channels,
                        error,
                    ]
                with self.assertRaisesRegex(LisaException, "tuning failed"):
                    _tune_mana_nic_for_ntttcp(self.node, "eth1", self.saved)
                self.assertEqual(len(self.saved), 1)

    def test_already_tuned_nic_is_not_changed(self) -> None:
        self.channels.current_channels = 32
        self.adaptive.adaptive = {"rx": False, "tx": False}
        _tune_mana_nic_for_ntttcp(self.node, "eth1", self.saved)
        self.ethtool.change_device_channels_info.assert_not_called()
        self.ethtool.set_device_coalesce_setting.assert_not_called()

    def test_non_mana_and_bsd_are_not_changed(self) -> None:
        for driver, os_type in (("mlx5_core", Ubuntu), ("mana", BSD)):
            with self.subTest(driver=driver, os_type=os_type):
                self.setUp()
                self.node.os = MagicMock(spec=os_type)
                self.ethtool.get_device_driver.return_value = driver
                _tune_mana_nic_for_ntttcp(self.node, "eth1", self.saved)
                self.assertEqual(self.saved, [])
                self.ethtool.change_device_channels_info.assert_not_called()

    def test_unsupported_query_does_not_register_snapshot(self) -> None:
        self.ethtool.get_device_channels_info.side_effect = (
            UnsupportedOperationException("unsupported")
        )
        _tune_mana_nic_for_ntttcp(self.node, "eth1", self.saved)
        self.assertEqual(self.saved, [])

    def test_restore_sets_both_on_and_off_adaptive_values(self) -> None:
        self.channels.current_channels = 32

        def resize(nic_name: str, count: int) -> None:
            self.channels.current_channels = count

        self.ethtool.change_device_channels_info.side_effect = resize
        _restore_mana_nic_settings(self.node, ("eth1", 16, {"rx": True, "tx": False}))
        self.ethtool.set_device_coalesce_setting.assert_has_calls(
            [
                call("eth1", "adaptive-rx", True),
                call().assert_exit_code(
                    message="Couldn't restore adaptive-rx on eth1."
                ),
                call("eth1", "adaptive-tx", False),
                call().assert_exit_code(
                    message="Couldn't restore adaptive-tx on eth1."
                ),
            ]
        )
        self.node.mark_dirty.assert_not_called()

    def test_restore_failure_marks_node_dirty_and_raises(self) -> None:
        self.ethtool.set_device_coalesce_setting.side_effect = LisaException(
            "restore failed"
        )
        with self.assertRaisesRegex(LisaException, "Failed to restore MANA settings"):
            _restore_mana_nic_settings(self.node, ("eth1", 16, {"rx": True}))
        self.node.mark_dirty.assert_called_once()
        self.node.log.warning.assert_not_called()

    def test_restore_readback_mismatch_marks_node_dirty(self) -> None:
        for channels, adaptive in ((32, {"rx": True}), (16, {"rx": False})):
            with self.subTest(channels=channels, adaptive=adaptive):
                self.setUp()
                self.channels.current_channels = channels
                self.adaptive.adaptive = adaptive
                with self.assertRaisesRegex(LisaException, "readback mismatch"):
                    _restore_mana_nic_settings(self.node, ("eth1", 16, {"rx": True}))
                self.node.mark_dirty.assert_called_once()

    def test_cleanup_attempts_both_nodes_and_preserves_test_error(self) -> None:
        self._check_cleanup(test_fails=True)

    def test_restore_failure_fails_successful_benchmark(self) -> None:
        self._check_cleanup(test_fails=False)

    def test_disconnected_tuned_node_is_marked_dirty(self) -> None:
        self._check_cleanup(test_fails=True, disconnected=True)

    def _check_cleanup(self, test_fails: bool, disconnected: bool = False) -> None:
        client = MagicMock()
        server = MagicMock()
        client.os = MagicMock(spec=Ubuntu)
        server.os = MagicMock(spec=Ubuntu)
        client.nics.default_nic = server.nics.default_nic = "eth0"
        client.is_connected = server.is_connected = True
        tools = [MagicMock(), MagicMock(), MagicMock(), MagicMock()]
        original_error = LisaException("benchmark failed")
        if test_fails:
            client.tools.__getitem__.return_value.get_thread_count.side_effect = (
                original_error
            )
        else:
            client.tools.__getitem__.return_value.get_thread_count.return_value = 32

        def tune(
            node: RemoteNode,
            nic_name: str,
            saved: List[Tuple[RemoteNode, ManaNicSettings]],
        ) -> None:
            saved.append((node, (nic_name, 16, {"rx": True})))
            if disconnected and node is client:
                client.is_connected = False
                client.execute.side_effect = LisaException("disconnected")

        module = "lisa.microsoft.testsuites.performance.common"
        with (
            patch(
                f"{module}.run_in_parallel",
                side_effect=[tools[:2], tools[2:]],
            ),
            patch(
                f"{module}.get_nic_datapath",
                return_value=NetworkDataPath.Sriov.value,
            ),
            patch(
                f"{module}._tune_mana_nic_for_ntttcp",
                side_effect=tune,
            ),
            patch(
                f"{module}._restore_mana_nic_settings",
                side_effect=[LisaException("restore failed"), None],
            ) as restore,
            patch(f"{module}.notifier.notify"),
            patch(f"{module}.time.sleep"),
        ):
            with self.assertRaises(LisaException) as raised:
                perf_ntttcp(
                    MagicMock(spec=TestResult),
                    server=server,
                    client=client,
                    connections=[1],
                    test_case_name="test",
                    tune_mana_nic=True,
                )
            if test_fails:
                self.assertIs(raised.exception, original_error)
            else:
                self.assertIn("restore failed", str(raised.exception))
            self.assertEqual(restore.call_count, 1 if disconnected else 2)
            if disconnected:
                client.mark_dirty.assert_called_once()
            for tool in tools[:2]:
                tool.restore_system.assert_called_once()
            client.log.error.assert_called()
