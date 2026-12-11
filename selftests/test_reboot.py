# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from datetime import datetime, timedelta
from threading import Event
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from func_timeout import FunctionTimedOut, func_set_timeout

from lisa.microsoft.testsuites.performance.common import perf_ntttcp
from lisa.tools import Date, Reboot, Uptime, Who
from lisa.util import LisaException


class RebootTestCase(TestCase):
    def setUp(self) -> None:
        self.reboot = Reboot.__new__(Reboot)
        self.reboot.node = MagicMock()
        self.reboot._log = MagicMock()
        self.reboot._command = "/sbin/reboot"
        self.date = MagicMock()
        self.reboot.node.tools = {Date: self.date}
        self.command_result = Mock(exit_code=0, stdout="", stderr="")
        self.reboot.node.execute.return_value = self.command_result
        self.boot_time = datetime(2026, 1, 1)

    def test_reconnects_before_remote_operation_after_uptime_wait(self) -> None:
        events = []
        boot_times = iter([self.boot_time, self.boot_time + timedelta(minutes=2)])
        current_times = iter(
            [
                self.boot_time + timedelta(seconds=20),
                self.boot_time + timedelta(seconds=61),
            ]
        )

        def get_last_boot_time() -> datetime:
            events.append("get_last_boot_time")
            return next(boot_times)

        def get_current_time() -> datetime:
            events.append("date_current")
            return next(current_times)

        self.reboot.node.close.side_effect = lambda: events.append("close")
        self.reboot.node.execute.side_effect = lambda *args, **kwargs: (
            events.append("execute") or self.command_result
        )
        self.date.current.side_effect = get_current_time

        with patch.object(
            self.reboot, "_get_last_boot_time", side_effect=get_last_boot_time
        ), patch.object(self.reboot, "_wait_ssh_session_stable"), patch(
            "lisa.tools.reboot.sleep", side_effect=lambda _: events.append("sleep")
        ):
            self.reboot.reboot()

        self.assertEqual(
            [
                "get_last_boot_time",
                "date_current",
                "sleep",
                "close",
                "date_current",
            ],
            events[:5],
        )

    def test_boot_time_falls_back_on_who_errors(self) -> None:
        uptime = Mock()
        uptime.since_time.return_value = self.boot_time + timedelta(seconds=37)
        self.reboot.node.tools = {Who: Mock(), Uptime: uptime}
        for error in (FunctionTimedOut(), LisaException("who failed")):
            with self.subTest(error=type(error).__name__), patch(
                "lisa.tools.reboot._who_last", side_effect=error
            ):
                uptime.reset_mock()
                self.assertEqual(self.boot_time, self.reboot._get_last_boot_time())
                uptime.since_time.assert_called_once_with(timeout=30)
                self.reboot._log.debug.assert_called()

    def test_boot_time_falls_back_on_real_decorator_timeout(self) -> None:
        release = Event()
        who = Mock()
        who.last_boot.side_effect = lambda: release.wait(5)
        uptime = Mock()
        uptime.since_time.return_value = self.boot_time
        self.reboot.node.tools = {Who: who, Uptime: uptime}
        timed_who = func_set_timeout(0.01)(lambda tool: tool.last_boot())
        try:
            with patch("lisa.tools.reboot._who_last", timed_who):
                self.assertEqual(self.boot_time, self.reboot._get_last_boot_time())
            uptime.since_time.assert_called_once_with(timeout=30)
        finally:
            release.set()

    def test_boot_time_does_not_fall_back_on_interrupts(self) -> None:
        uptime = Mock()
        self.reboot.node.tools = {Who: Mock(), Uptime: uptime}
        for error in (KeyboardInterrupt(), SystemExit()):
            with self.subTest(error=type(error).__name__), patch(
                "lisa.tools.reboot._who_last", side_effect=error
            ), self.assertRaises(type(error)):
                self.reboot._get_last_boot_time()
        uptime.since_time.assert_not_called()

    def test_boot_time_preserves_fallback_failure(self) -> None:
        error = LisaException("uptime failed")
        uptime = Mock()
        uptime.since_time.side_effect = error
        self.reboot.node.tools = {Who: Mock(), Uptime: uptime}
        with patch(
            "lisa.tools.reboot._who_last", side_effect=FunctionTimedOut()
        ), self.assertRaises(LisaException) as raised:
            self.reboot._get_last_boot_time()
        self.assertIs(error, raised.exception)

    def test_mixed_boot_time_sources_do_not_confirm_same_boot(self) -> None:
        for fallback_first in (False, True):
            with self.subTest(fallback_first=fallback_first):
                uptime = Mock()
                uptime.since_time.return_value = self.boot_time + timedelta(seconds=37)
                self.reboot.node.tools = {Who: Mock(), Uptime: uptime}
                readings = [self.boot_time, LisaException("who unavailable")]
                if fallback_first:
                    readings.reverse()
                timer = Mock()
                timer.elapsed.side_effect = [0, 301]
                with patch("lisa.tools.reboot._who_last", side_effect=readings), patch(
                    "lisa.tools.reboot.create_timer", return_value=timer
                ), patch.object(self.reboot, "_wait_before_reboot"), patch.object(
                    self.reboot, "_trigger_reboot"
                ), patch.object(
                    self.reboot, "_wait_ssh_session_stable"
                ) as stable, self.assertRaisesRegex(
                    LisaException, "may not perform reboot"
                ):
                    self.reboot.reboot()
                stable.assert_not_called()

    def test_newer_boot_is_confirmed_after_who_timeout(self) -> None:
        uptime = Mock()
        uptime.since_time.return_value = self.boot_time + timedelta(
            minutes=2, seconds=37
        )
        self.reboot.node.tools = {Who: Mock(), Uptime: uptime}
        timer = Mock()
        timer.elapsed.side_effect = [0, 0, 301]
        with patch(
            "lisa.tools.reboot._who_last",
            side_effect=[self.boot_time, FunctionTimedOut()],
        ), patch("lisa.tools.reboot.create_timer", return_value=timer), patch.object(
            self.reboot, "_wait_before_reboot"
        ), patch.object(
            self.reboot, "_trigger_reboot"
        ), patch.object(
            self.reboot, "_wait_ssh_session_stable"
        ) as stable:
            self.reboot.reboot()
        stable.assert_called_once_with(300)

    def test_older_boot_time_does_not_confirm_reboot(self) -> None:
        timer = Mock()
        timer.elapsed.side_effect = [0, 301]
        with patch.object(
            self.reboot,
            "_get_last_boot_time",
            return_value=self.boot_time - timedelta(minutes=1),
        ), self.assertRaisesRegex(LisaException, "may not perform reboot"):
            self.reboot._wait_for_reboot(self.boot_time, 300, timer)

    def test_uptime_forwards_execution_timeout(self) -> None:
        uptime = Uptime.__new__(Uptime)
        with patch.object(
            uptime, "run", return_value=Mock(stdout="2026-01-01 00:00:37")
        ) as run:
            self.assertEqual(
                self.boot_time + timedelta(seconds=37), uptime.since_time(timeout=7)
            )
        self.assertEqual(7, run.call_args.kwargs["timeout"])


class RebootPerformanceCleanupTestCase(TestCase):
    def setUp(self) -> None:
        self.client = MagicMock(name="client")
        self.server = MagicMock(name="server")
        self.client.is_connected = False
        self.server.is_connected = True
        self.client.name = "client"
        self.client.execute.side_effect = LisaException("SSH unavailable")
        self.client.tools.__getitem__.return_value.get_thread_count.return_value = 4
        self.client_ntttcp = MagicMock(node=self.client)
        self.server_ntttcp = MagicMock(node=self.server)
        self.tools = [
            [self.client_ntttcp, self.server_ntttcp],
            [MagicMock(node=self.client), MagicMock(node=self.server)],
        ]

    def test_unreachable_cleanup_preserves_original_error(self) -> None:
        for error in (
            LisaException("original reboot failure"),
            FunctionTimedOut(),
            KeyboardInterrupt(),
            SystemExit(),
        ):
            with self.subTest(error=type(error).__name__), patch(
                "lisa.microsoft.testsuites.performance.common.run_in_parallel",
                side_effect=self.tools,
            ), patch("lisa.microsoft.testsuites.performance.common.time.sleep"):
                self.client_ntttcp.setup_system.side_effect = error
                with self.assertRaises(type(error)) as raised:
                    perf_ntttcp(
                        Mock(),
                        server=self.server,
                        client=self.client,
                        connections=[20480],
                        test_case_name="reboot regression",
                    )
                self.assertIs(error, raised.exception)
                self.client.log.error.assert_called()

    def test_unreachable_cleanup_fails_after_successful_test(self) -> None:
        with patch(
            "lisa.microsoft.testsuites.performance.common.run_in_parallel",
            side_effect=self.tools,
        ), patch(
            "lisa.microsoft.testsuites.performance.common.get_nic_datapath",
            return_value="Synthetic",
        ), patch(
            "lisa.microsoft.testsuites.performance.common.notifier.notify"
        ), patch(
            "lisa.microsoft.testsuites.performance.common.time.sleep"
        ), self.assertRaisesRegex(
            LisaException, "VM client can't be connected"
        ):
            try:
                raise ValueError("unrelated caller exception")
            except ValueError:
                perf_ntttcp(
                    Mock(),
                    server=self.server,
                    client=self.client,
                    connections=[1],
                    test_case_name="reboot regression",
                )
        self.client_ntttcp.create_ntttcp_tcp_performance_message.assert_called_once()

    def test_restore_failure_preserves_original_error(self) -> None:
        for error in (LisaException("original reboot failure"), FunctionTimedOut()):
            with self.subTest(error=type(error).__name__), patch(
                "lisa.microsoft.testsuites.performance.common.run_in_parallel",
                side_effect=self.tools,
            ), patch("lisa.microsoft.testsuites.performance.common.time.sleep"):
                self.client_ntttcp.setup_system.side_effect = error
                self.server_ntttcp.restore_system.side_effect = LisaException(
                    "restore failed"
                )
                with self.assertRaises(type(error)) as raised:
                    perf_ntttcp(
                        Mock(),
                        server=self.server,
                        client=self.client,
                        connections=[20480],
                        test_case_name="reboot regression",
                    )
                self.assertIs(error, raised.exception)
                self.client.log.error.assert_called()

    def test_restore_failure_fails_after_successful_test(self) -> None:
        self.client.is_connected = True
        error = LisaException("restore failed")
        self.server_ntttcp.restore_system.side_effect = error
        with patch(
            "lisa.microsoft.testsuites.performance.common.run_in_parallel",
            side_effect=self.tools,
        ), patch(
            "lisa.microsoft.testsuites.performance.common.get_nic_datapath",
            return_value="Synthetic",
        ), patch(
            "lisa.microsoft.testsuites.performance.common.notifier.notify"
        ), self.assertRaises(
            LisaException
        ) as raised:
            perf_ntttcp(
                Mock(),
                server=self.server,
                client=self.client,
                connections=[1],
                test_case_name="reboot regression",
            )
        self.assertIs(error, raised.exception)
        self.client_ntttcp.create_ntttcp_tcp_performance_message.assert_called_once()
