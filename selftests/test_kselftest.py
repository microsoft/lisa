# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import functools
from io import StringIO
from pathlib import Path, PurePosixPath
from subprocess import TimeoutExpired
from typing import Dict, Optional
from unittest import TestCase
from unittest.mock import MagicMock, call, mock_open, patch

from lisa.messages import TestStatus
from lisa.microsoft.testsuites.kselftest import kselftest, kselftest_runner
from lisa.microsoft.testsuites.kselftest.kselftest import Kselftest
from lisa.tools import Df, Python, RemoteCopy
from lisa.util import LisaException
from lisa.util.process import ExecutableResult


class KselftestTestCase(TestCase):
    def setUp(self) -> None:
        self.tool = Kselftest.__new__(Kselftest)
        self.node = MagicMock()
        # Python 3.9 rejects lazy mock attributes beginning with "assert".
        self.node.execute.return_value = MagicMock(
            spec=ExecutableResult, assert_exit_code=MagicMock()
        )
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

    def test_setup_failure_cannot_publish_stale_results(self) -> None:
        def initialize(
            artifact: Dict[str, Optional[str]], *args: object, **kwargs: object
        ) -> MagicMock:
            artifact["output"] = ""
            return MagicMock(spec=ExecutableResult, assert_exit_code=MagicMock())

        def read_results(artifact: Dict[str, Optional[str]]) -> str:
            output = artifact["output"]
            if output is None:
                raise FileNotFoundError("no results file")
            return output

        for stale_output in (None, "ok 1 selftests: pidfd: stale\n"):
            for setup_failure in ("listing", "filtering"):
                with self.subTest(stale_output=stale_output, failure=setup_failure):
                    artifact = {"output": stale_output}
                    failure = AssertionError("failed to list tests")
                    listing = MagicMock(
                        spec=ExecutableResult,
                        stdout="pidfd:test\n",
                        assert_exit_code=MagicMock(),
                    )

                    if setup_failure == "listing":
                        listing.assert_exit_code.side_effect = failure
                    result_file = mock_open()
                    result_file.return_value.read.side_effect = functools.partial(
                        read_results, artifact
                    )
                    with patch.object(
                        self.node,
                        "execute",
                        side_effect=functools.partial(initialize, artifact),
                    ) as initialize_file, patch.object(
                        self.tool, "run", return_value=listing
                    ), patch(
                        "builtins.open", result_file
                    ), patch.object(
                        kselftest, "send_sub_test_result_message"
                    ) as publish:
                        with self.assertRaises((AssertionError, LisaException)) as ctx:
                            self.tool.run_all(
                                MagicMock(), ".", run_collections=["missing"]
                            )

                    if setup_failure == "listing":
                        self.assertIs(ctx.exception, failure)
                    else:
                        self.assertIn("No kselftests selected", str(ctx.exception))
                    initialize_file.assert_called_once()
                    self.assertIn(
                        "kselftest-results.txt", initialize_file.call_args.args[0]
                    )
                    self.assertEqual(artifact["output"], "")
                    publish.assert_not_called()

    def test_recovery_failure_preserves_execution_error_and_context(self) -> None:
        for recovery_step in ("copy", "read"):
            with self.subTest(recovery_step=recovery_step):
                failure = AssertionError("failed to execute the kselftest runner")
                recovery_error = FileNotFoundError("failed to recover results")
                with patch.object(
                    self.tool, "_run_tests", side_effect=failure
                ), patch.object(
                    self.node.tools[RemoteCopy],
                    "copy_to_local",
                    side_effect=recovery_error if recovery_step == "copy" else None,
                ), patch(
                    "builtins.open",
                    side_effect=recovery_error if recovery_step == "read" else None,
                ), patch.object(
                    kselftest, "send_sub_test_result_message"
                ) as publish:
                    with self.assertRaises(AssertionError) as context:
                        self.tool.run_all(MagicMock(), ".")

                self.assertIs(context.exception, failure)
                self.assertIs(context.exception.__cause__, recovery_error)
                publish.assert_not_called()

    def test_failed_initialization_does_not_run_or_collect_stale_results(self) -> None:
        failure = AssertionError("failed to initialize kselftest results")
        self.node.execute.return_value.assert_exit_code.side_effect = failure
        with patch.object(self.tool, "_run_tests") as run_tests, patch.object(
            kselftest, "send_sub_test_result_message"
        ) as publish:
            with self.assertRaises(AssertionError) as context:
                self.tool.run_all(MagicMock(), ".")

        self.assertIs(context.exception, failure)
        run_tests.assert_not_called()
        self.node.tools[RemoteCopy].copy_to_local.assert_not_called()
        publish.assert_not_called()

    def test_recovery_error_without_execution_failure_is_not_suppressed(self) -> None:
        failure = FileNotFoundError("failed to copy results")
        with patch.object(self.tool, "_run_tests"), patch.object(
            self.node.tools[RemoteCopy], "copy_to_local", side_effect=failure
        ):
            with self.assertRaises(FileNotFoundError) as context:
                self.tool.run_all(MagicMock(), ".")

        self.assertIs(context.exception, failure)

    def test_helper_is_staged_outside_readonly_installation(self) -> None:
        self.tool._installed_path = PurePosixPath("/opt/kselftest")
        self.tool._command = self.tool._installed_path / "run_kselftest.sh"
        self.tool._log = MagicMock()
        working_path = PurePosixPath("/work/tools/kselftest")
        helper = working_path / "lisa_kselftest_runner.py"
        for run_as_root in (False, True):
            with self.subTest(run_as_root=run_as_root), patch.object(
                self.tool, "get_tool_path", return_value=working_path
            ) as get_tool_path, patch.object(
                self.tool,
                "run",
                return_value=MagicMock(
                    spec=ExecutableResult,
                    stdout="pidfd:test\n",
                    assert_exit_code=MagicMock(),
                ),
            ):
                self.node.tools[Python].run.return_value = MagicMock(
                    spec=ExecutableResult, assert_exit_code=MagicMock()
                )
                self.tool._run_tests(
                    result_file="/work/kselftest-results.txt",
                    work_dir=self.tool._installed_path,
                    run_test_as_root=run_as_root,
                    run_collections=None,
                    skip_tests=None,
                    timeout=60,
                    env_var_dict={},
                )

            get_tool_path.assert_called_once_with()
            self.assertEqual(self.node.shell.copy.call_args.args[1], helper)
            invocation = self.node.tools[Python].run.call_args
            self.assertIn(str(helper), invocation.args[0])
            self.assertIn(
                "--runner /opt/kselftest/run_kselftest.sh", invocation.args[0]
            )
            self.assertEqual(invocation.kwargs["sudo"], run_as_root)


class KselftestRunnerTestCase(TestCase):
    def test_legacy_and_modern_runner_options_preserve_tap_outcomes(self) -> None:
        for supports_flag, output, exit_code in (
            (False, "ok 1 selftests: pidfd: test\n", 0),
            (False, "not ok 1 selftests: pidfd: test # exit=1\n", 1),
            (False, "ok 1 selftests: pidfd: test # SKIP\n", 4),
            (True, "not ok 1 selftests: pidfd: test # exit=1\n", 0),
        ):
            with self.subTest(supports_flag=supports_flag, exit_code=exit_code):
                runner = MagicMock(spec=Path)
                runner.read_bytes.return_value = (
                    b"-f | --no-error-on-fail)" if supports_flag else b"-t | --test)"
                )
                result_file = MagicMock(spec=Path)
                process = MagicMock(returncode=exit_code, pid=200)
                with patch.object(
                    kselftest_runner, "_get_timeout", return_value=45
                ), patch.object(
                    kselftest_runner.tempfile,
                    "TemporaryFile",
                    return_value=StringIO(output),
                ), patch.object(
                    kselftest_runner.subprocess, "Popen", return_value=process
                ) as popen, patch.object(
                    kselftest_runner, "_kill_session"
                ), patch(
                    "builtins.print"
                ):
                    kselftest_runner.run_tests(runner, ["pidfd:test"], result_file, 60)

                expected_command = [str(runner)]
                if supports_flag:
                    expected_command.append("-f")
                expected_command.extend(["-t", "pidfd:test"])
                self.assertEqual(popen.call_args.args[0], expected_command)
                log = result_file.open.return_value.__enter__.return_value
                log.write.assert_called_once_with(output)
                log.flush.assert_called_once()

    def test_nonzero_execution_flushes_partial_and_preceding_results(self) -> None:
        passed = "ok 1 selftests: pidfd: passed\n"
        for supports_flag, exit_code, partial in (
            (True, 1, "ok 1 selftests: pidfd: partial\n"),
            (False, 1, "ok 1 selftests: pidfd: partial\n"),
            (False, 2, "not ok 1 selftests: pidfd: partial\n"),
            (True, 2, "runner setup failed\n"),
        ):
            with self.subTest(supports_flag=supports_flag, exit_code=exit_code):
                runner = MagicMock(spec=Path)
                runner.read_bytes.return_value = (
                    b"--no-error-on-fail" if supports_flag else b"-t | --test)"
                )
                result_file = MagicMock(spec=Path)
                with patch.object(
                    kselftest_runner, "_get_timeout", return_value=45
                ), patch.object(
                    kselftest_runner.tempfile,
                    "TemporaryFile",
                    side_effect=[StringIO(passed), StringIO(partial)],
                ), patch.object(
                    kselftest_runner.subprocess,
                    "Popen",
                    side_effect=[
                        MagicMock(returncode=0, pid=200),
                        MagicMock(returncode=exit_code, pid=201),
                    ],
                ), patch.object(
                    kselftest_runner, "_kill_session"
                ), patch(
                    "builtins.print"
                ):
                    with self.assertRaisesRegex(RuntimeError, f"exit={exit_code}"):
                        kselftest_runner.run_tests(
                            runner, ["pidfd:passed", "pidfd:partial"], result_file, 60
                        )

                log = result_file.open.return_value.__enter__.return_value
                self.assertEqual(
                    log.write.call_args_list, [call(passed), call(partial)]
                )
                self.assertEqual(log.flush.call_count, 2)

    def test_overall_timeout_still_flushes_synthetic_result(self) -> None:
        runner = MagicMock(spec=Path)
        runner.read_bytes.return_value = b"--no-error-on-fail"
        result_file = MagicMock(spec=Path)
        process = MagicMock(pid=200, returncode=-9)
        process.wait.side_effect = [TimeoutExpired("runner", 1), None]
        with patch.object(
            kselftest_runner, "_get_timeout", return_value=45
        ), patch.object(
            kselftest_runner.time, "monotonic", side_effect=[0, 0]
        ), patch.object(
            kselftest_runner.tempfile, "TemporaryFile", return_value=StringIO("")
        ), patch.object(
            kselftest_runner.subprocess, "Popen", return_value=process
        ), patch.object(
            kselftest_runner, "_kill_session"
        ) as kill_session, patch(
            "builtins.print"
        ):
            with self.assertRaisesRegex(TimeoutError, "overall timeout"):
                kselftest_runner.run_tests(runner, ["pidfd:hung"], result_file, 1)

        log = result_file.open.return_value.__enter__.return_value
        self.assertIn(
            "not ok 1 selftests: pidfd: hung # TIMEOUT 1 seconds",
            log.write.call_args.args[0],
        )
        log.flush.assert_called_once()
        kill_session.assert_called_once_with(200)

    def test_cleanup_failures_flush_captured_output_and_timeout_result(self) -> None:
        captured = "ok 1 selftests: pidfd: preceding\n"
        for failure_kind in ("reap", "session", "both"):
            with self.subTest(failure_kind=failure_kind):
                runner = MagicMock(spec=Path)
                runner.read_bytes.return_value = b"--no-error-on-fail"
                result_file = MagicMock(spec=Path)
                process = MagicMock(pid=200, returncode=None)
                reap_error = TimeoutExpired("runner", 5)
                cleanup_error = RuntimeError("session still has live processes")
                process.wait.side_effect = [
                    TimeoutExpired("runner", 1),
                    reap_error if failure_kind in ("reap", "both") else None,
                ]
                with patch.object(
                    kselftest_runner, "_get_timeout", return_value=45
                ), patch.object(
                    kselftest_runner.tempfile,
                    "TemporaryFile",
                    return_value=StringIO(captured),
                ), patch.object(
                    kselftest_runner.subprocess, "Popen", return_value=process
                ), patch.object(
                    kselftest_runner,
                    "_kill_session",
                    side_effect=(
                        cleanup_error if failure_kind in ("session", "both") else None
                    ),
                ), patch(
                    "builtins.print"
                ):
                    with self.assertRaises((TimeoutExpired, RuntimeError)) as context:
                        kselftest_runner.run_tests(
                            runner, ["pidfd:hung"], result_file, 60
                        )

                expected_error = (
                    cleanup_error if failure_kind == "session" else reap_error
                )
                self.assertIs(context.exception, expected_error)
                if failure_kind == "both":
                    self.assertIs(context.exception.__cause__, cleanup_error)
                log = result_file.open.return_value.__enter__.return_value
                output = log.write.call_args.args[0]
                self.assertTrue(output.startswith(captured))
                self.assertIn("not ok 1 selftests: pidfd: hung # TIMEOUT", output)
                self.assertNotIn("cleaned up its process session", output)
                log.flush.assert_called_once()
                process.wait.assert_any_call(timeout=5)

    def test_kill_session_rescans_for_children_forked_during_cleanup(self) -> None:
        parent = MagicMock()
        parent.parent.name = "201"
        parent.read_bytes.return_value = b"201 (parent) S 1 201 200 0"
        child = MagicMock()
        child.parent.name = "202"
        child.read_bytes.return_value = b"202 (child) S 1 202 200 0"
        zombie = MagicMock()
        zombie.parent.name = "202"
        zombie.read_bytes.return_value = (
            b"202 (child) Z 1 202 200 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 123"
        )
        unrelated = MagicMock()
        unrelated.parent.name = "100"
        unrelated.read_bytes.return_value = b"100 (host) S 1 100 100 0"
        with patch.object(
            Path,
            "glob",
            side_effect=[
                [parent, unrelated],
                [child, unrelated],
                [zombie, unrelated],
            ],
        ) as scan, patch.object(kselftest_runner, "signal") as signals, patch.object(
            kselftest_runner.os, "kill", create=True
        ) as kill, patch.object(
            kselftest_runner.time, "sleep"
        ):
            kselftest_runner._kill_session(200)

        self.assertEqual(scan.call_count, 3)
        self.assertEqual(
            kill.call_args_list,
            [call(201, signals.SIGKILL), call(202, signals.SIGKILL)],
        )

    def test_kill_session_checks_workers_of_zombie_leaders_on_every_scan(self) -> None:
        for thread_counts in ((2, 1), (1,), (3, 2, 1)):
            with self.subTest(thread_counts=thread_counts):
                leader = MagicMock()
                leader.parent.name = "201"
                leader.read_bytes.side_effect = [
                    b"201 (zombie leader) Z 1 201 200 0 -1 "
                    b"0 0 0 0 0 0 0 0 0 20 0 " + str(count).encode("ascii") + b" 0 123"
                    for count in thread_counts
                ]
                unrelated = MagicMock()
                unrelated.parent.name = "100"
                unrelated.read_bytes.return_value = b"100 (host) Z 1 100 100 0"
                with patch.object(
                    Path, "glob", return_value=[leader, unrelated]
                ) as scan, patch.object(
                    kselftest_runner, "signal"
                ) as signals, patch.object(
                    kselftest_runner.os, "kill", create=True
                ) as kill, patch.object(
                    kselftest_runner.time, "sleep"
                ):
                    kselftest_runner._kill_session(200)

                self.assertEqual(scan.call_count, len(thread_counts))
                self.assertEqual(
                    kill.call_args_list,
                    [call(201, signals.SIGKILL)] * (len(thread_counts) - 1),
                )

    def test_kill_session_reports_survivors_after_bounded_retries(self) -> None:
        survivor = MagicMock()
        survivor.parent.name = "201"
        survivor.read_bytes.return_value = b"201 (blocked) D 1 201 200 0"
        with patch.object(Path, "glob", return_value=[survivor]) as scan, patch.object(
            kselftest_runner, "signal"
        ), patch.object(kselftest_runner.os, "kill", create=True) as kill, patch.object(
            kselftest_runner.time, "sleep"
        ):
            with self.assertRaisesRegex(RuntimeError, "201"):
                kselftest_runner._kill_session(200)

        self.assertEqual(kill.call_count, 10)
        self.assertEqual(scan.call_count, 11)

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
            Path, "glob", side_effect=[[unrelated, member, leader], []]
        ), patch.object(kselftest_runner, "signal") as signals, patch.object(
            kselftest_runner.os, "kill", create=True
        ) as kill, patch.object(
            kselftest_runner.time, "sleep"
        ):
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
            Path, "glob", side_effect=[[vanished, member, leader], []]
        ), patch.object(kselftest_runner, "signal") as signals, patch.object(
            kselftest_runner.os,
            "kill",
            create=True,
            side_effect=[ProcessLookupError, None],
        ) as kill, patch.object(
            kselftest_runner.time, "sleep"
        ):
            kselftest_runner._kill_session(200)

        self.assertEqual(
            kill.call_args_list,
            [call(201, signals.SIGKILL), call(200, signals.SIGKILL)],
        )
