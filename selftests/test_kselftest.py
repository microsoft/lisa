# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, call, mock_open, patch

from lisa.messages import TestStatus
from lisa.microsoft.testsuites.kselftest import kselftest, kselftest_runner
from lisa.microsoft.testsuites.kselftest.kselftest import Kselftest
from lisa.tools import Df, RemoteCopy


class KselftestTestCase(TestCase):
    def setUp(self) -> None:
        self.tool = Kselftest.__new__(Kselftest)
        self.node = MagicMock()
        self.tool.node = self.node
        self.node.tools[Df].get_filesystem_available_space.return_value = 2
        self.tool._working_path = "."
        self.tool._tar_file_path = ""

    def test_execution_failure_publishes_partial_results_before_raising(self) -> None:
        output = (
            "ok 1 selftests: pidfd: passed\n"
            "not ok 2 selftests: pidfd: failed # exit=1\n"
            "ok 3 selftests: pidfd: skipped # SKIP\n"
            "not ok 1 selftests: pidfd: hung # TIMEOUT 5 seconds\n"
        )
        failure = AssertionError("failed to execute the kselftest runner")
        with patch.object(self.tool, "_run_tests", side_effect=failure), patch(
            "builtins.open", mock_open(read_data=output)
        ), patch.object(kselftest, "send_sub_test_result_message") as publish:
            with self.assertRaises(AssertionError) as context:
                self.tool.run_all(MagicMock(), ".")

        self.assertIs(context.exception, failure)
        self.node.tools[RemoteCopy].copy_to_local.assert_called_once()
        self.assertEqual(
            [
                (message.kwargs["test_case_name"], message.kwargs["test_status"])
                for message in publish.call_args_list
            ],
            [
                ("passed", TestStatus.PASSED),
                ("failed", TestStatus.FAILED),
                ("skipped", TestStatus.SKIPPED),
                ("hung", TestStatus.FAILED),
            ],
        )

    def test_execution_failure_still_raises_when_partial_results_pass(self) -> None:
        failure = AssertionError("failed to execute the kselftest runner")
        with patch.object(self.tool, "_run_tests", side_effect=failure), patch(
            "builtins.open",
            mock_open(read_data="ok 1 selftests: pidfd: passed\n"),
        ), patch.object(kselftest, "send_sub_test_result_message") as publish:
            with self.assertRaises(AssertionError) as context:
                self.tool.run_all(MagicMock(), ".")

        self.assertIs(context.exception, failure)
        publish.assert_called_once()

    def test_completed_execution_preserves_result_validation(self) -> None:
        for tap_status, failed in (("ok", False), ("not ok", True)):
            with self.subTest(tap_status=tap_status), patch.object(
                self.tool, "_run_tests"
            ), patch(
                "builtins.open",
                mock_open(read_data=f"{tap_status} 1 selftests: pidfd: test\n"),
            ), patch.object(
                kselftest, "send_sub_test_result_message"
            ) as publish:
                if failed:
                    with self.assertRaisesRegex(AssertionError, "kselftests failed"):
                        self.tool.run_all(MagicMock(), ".")
                else:
                    results = self.tool.run_all(MagicMock(), ".")
                    self.assertEqual(results[0].status, TestStatus.PASSED)
                publish.assert_called_once()


class KselftestRunnerTestCase(TestCase):
    def test_kill_session_handles_non_utf8_names_and_embedded_parentheses(self) -> None:
        unrelated = MagicMock()
        unrelated.parent.name = "100"
        unrelated.read_bytes.return_value = b"100 (other\xff)name) S 1 100 100 0"
        unrelated.read_text.side_effect = UnicodeDecodeError(
            "utf-8", b"\xff", 0, 1, "invalid start byte"
        )
        member = MagicMock()
        member.parent.name = "201"
        member.read_bytes.return_value = b"201 (child\xfe)name) S 1 201 200 0"
        leader = MagicMock()
        leader.parent.name = "200"
        leader.read_bytes.return_value = b"200 (runner) S 1 200 200 0"

        with patch.object(
            Path, "glob", return_value=[unrelated, member, leader]
        ), patch.object(kselftest_runner, "signal") as signals, patch.object(
            kselftest_runner.os, "kill", create=True
        ) as kill:
            kselftest_runner._kill_session(200)

        self.assertEqual(
            kill.call_args_list,
            [call(201, signals.SIGKILL), call(200, signals.SIGKILL)],
        )

    def test_kill_session_continues_when_processes_disappear(self) -> None:
        vanished = MagicMock()
        vanished.read_bytes.side_effect = FileNotFoundError
        vanished.read_text.side_effect = FileNotFoundError
        member = MagicMock()
        member.parent.name = "201"
        member.read_bytes.return_value = b"201 (child) S 1 201 200 0"
        leader = MagicMock()
        leader.parent.name = "200"
        leader.read_bytes.return_value = b"200 (runner) S 1 200 200 0"

        with patch.object(
            Path, "glob", return_value=[vanished, member, leader]
        ), patch.object(kselftest_runner, "signal") as signals, patch.object(
            kselftest_runner.os,
            "kill",
            create=True,
            side_effect=[ProcessLookupError, None],
        ) as kill:
            kselftest_runner._kill_session(200)

        self.assertEqual(
            kill.call_args_list,
            [call(201, signals.SIGKILL), call(200, signals.SIGKILL)],
        )
