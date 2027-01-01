# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import asyncio
import subprocess
import sys
import textwrap
from typing import Any, Callable, Dict, List, Optional
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from func_timeout import FunctionTimedOut

from lisa import Environment
from lisa.environment import EnvironmentStatus
from lisa.messages import TestResultMessage, TestStatus
from lisa.microsoft.testsuites.azure.asr_540_result import AsrTestResult
from lisa.microsoft.testsuites.azure.asr_540_runner import AsrLisaRunner
from lisa.microsoft.testsuites.azure.asr_540_runner import AsrRootRunner as RootRunner
from lisa.microsoft.testsuites.azure.asr_540_runner import AsrRunHook
from lisa.notifiers.text_result import TextResult, TextResultSchema
from lisa.testsuite import TestResult
from lisa.util import LisaException
from lisa.variable import VariableEntry
from selftests import test_testsuite as suite_test_helpers
from selftests.runners.test_lisa_runner import (
    generate_runner as _generate_ordinary_runner,
)


def generate_runner() -> AsrLisaRunner:
    runner = _generate_ordinary_runner()
    return AsrLisaRunner(
        runner._runbook_builder, runner._runbook, 0, {}, approved_root=True
    )


class AsrTestSuiteTestCase(TestCase):
    case_results: List[TestResult]
    default_env: Environment

    def generate_suite_instance(self) -> suite_test_helpers.MockTestSuite:
        return suite_test_helpers.TestSuiteTestCase.generate_suite_instance(
            self  # type: ignore[arg-type]
        )

    def setUp(self) -> None:
        suite_test_helpers.cleanup_cases_metadata()

    def test_only_isolated_after_case_timeouts_fail_a_passing_case(self) -> None:
        suite = self.generate_suite_instance()
        for isolated, error in (
            (True, FunctionTimedOut()),
            (False, FunctionTimedOut()),
            (True, LisaException("ordinary hook failure")),
            (True, TimeoutError("hook-reported timeout")),
        ):
            with self.subTest(isolated=isolated, error=error):
                environment = Mock(status=EnvironmentStatus.Deployed)
                environment.platform._azure_runbook.isolated_shared_resources = isolated
                result_type = AsrTestResult if isolated else TestResult
                result = result_type("test", self.case_results[0].runtime_data)
                result.runtime_data.ignore_failure = True
                result.set_status(TestStatus.PASSED, "")
                with patch("lisa.testsuite.func_timeout", side_effect=error):
                    suite._TestSuite__after_case(  # type: ignore[attr-defined]
                        case_result=result,
                        timeout=1,
                        test_kwargs={"environment": environment, "result": result},
                        log=Mock(),
                    )
                timed_out = isolated and isinstance(error, FunctionTimedOut)
                self.assertEqual(
                    TestStatus.FAILED if timed_out else TestStatus.PASSED,
                    result.status,
                )
                self.assertEqual(
                    EnvironmentStatus.Bad if timed_out else EnvironmentStatus.Deployed,
                    environment.status,
                )

    def test_isolated_terminal_result_is_published_once_after_the_hook(self) -> None:
        for isolated, hook_error in (
            (True, None),
            (True, FunctionTimedOut()),
            (True, LisaException("ordinary hook failure")),
            (False, FunctionTimedOut()),
        ):
            with self.subTest(isolated=isolated, hook_error=hook_error):
                self._assert_terminal_notification(isolated, hook_error)

    def _assert_terminal_notification(
        self,
        isolated: bool,
        hook_error: Optional[BaseException],
        *,
        fail_body: bool = False,
    ) -> TestResult:
        suite_test_helpers.cleanup_cases_metadata()
        suite = self.generate_suite_instance()
        suite.set_fail_phase(fail_case_count=1 if fail_body else 0)
        self.default_env.platform = Mock()
        self.default_env.platform._azure_runbook.isolated_shared_resources = isolated
        self.default_env.status = EnvironmentStatus.Deployed
        original = self.case_results[0]
        result_type = AsrTestResult if isolated else TestResult
        result = result_type(original.id_, original.runtime_data)
        result.runtime_data.ignore_failure = not fail_body
        output = TextResult(TextResultSchema(type="text_result"))
        output._received_messages = []
        hook_called = []

        def receive(message: Any) -> None:
            if isinstance(message, TestResultMessage):
                output._received_message(message)

        def invoke(
            timeout: int, func: Callable[..., Any], kwargs: Dict[str, Any]
        ) -> None:
            if func.__name__ == "after_case":
                hook_called.append(True)
                self.assertEqual(0 if isolated else 1, len(output._received_messages))
                if hook_error is not None:
                    raise hook_error
            func(**kwargs)

        with patch("lisa.testsuite.func_timeout", side_effect=invoke), patch(
            "lisa.testsuite.notifier.notify", side_effect=receive
        ):
            suite.start(
                environment=self.default_env,
                case_results=[result],
                case_variables={},
            )
        self.assertEqual([True], hook_called)
        expected = (
            TestStatus.FAILED
            if isolated and isinstance(hook_error, FunctionTimedOut)
            else TestStatus.PASSED
        )
        self.assertEqual(expected, result.status)
        self.assertEqual(
            [expected], [item.status for item in output._received_messages]
        )
        self.assertEqual(result.stacktrace, output._received_messages[0].stacktrace)
        if expected == TestStatus.FAILED:
            self.assertEqual(EnvironmentStatus.Bad, self.default_env.status)
        return result

    def test_isolated_hook_timeout_preserves_original_failure_traceback(self) -> None:
        result = self._assert_terminal_notification(
            True, FunctionTimedOut(), fail_body=True
        )
        stacktrace = result.stacktrace or ""
        self.assertIn("in mock_ut1", stacktrace)
        self.assertIn("LisaException: mock_ut1 failed", stacktrace)
        self.assertIn("_IsolatedTimeoutError: time out", stacktrace)
        self.assertLess(
            stacktrace.index("in mock_ut1"), stacktrace.index("__after_case")
        )
        self.assertIn("failed. LisaException: mock_ut1 failed", result.message)
        self.assertIn("after_case failed.", result.message)


class AsrExtensionWiringTestCase(TestCase):
    def test_ordinary_filters_are_not_resolved_before_transformers(self) -> None:
        builder = Mock()
        builder.raw_data = {
            "testcase": [{"type": "lisa", "criteria": {"name": "$(produced_later)"}}]
        }
        builder.variables = {}
        builder.partial_resolve.side_effect = LisaException("variable is unavailable")
        self.assertIsNone(AsrRunHook().get_root_runner(builder))
        builder.partial_resolve.assert_not_called()
        builder.resolve.assert_not_called()

    def test_variable_resolved_types_select_and_validate_the_asr_root(self) -> None:
        builder = Mock()
        builder.raw_data = {"testcase": [{"type": "$(runner_type)"}]}
        builder.variables = {"runner_type": VariableEntry("runner_type", "asr_540")}
        builder.partial_resolve.return_value = [{"type": "asr_540"}]
        builder.resolve.return_value.transformer = []
        self.assertIs(RootRunner, AsrRunHook().get_root_runner(builder))
        builder.partial_resolve.return_value.append({"type": "lisa"})
        with self.assertRaisesRegex(LisaException, "mix runner"):
            AsrRunHook().get_root_runner(builder)
        builder.partial_resolve.return_value = [{"type": "asr_540"}]
        builder.resolve.return_value.transformer = [Mock()]
        with self.assertRaisesRegex(LisaException, "transformers"):
            AsrRunHook().get_root_runner(builder)

    def test_unresolved_ordinary_runner_types_can_wait_for_transformers(self) -> None:
        builder = Mock()
        builder.raw_data = {"testcase": [{"type": "$(produced_later)"}]}
        builder.variables = {}
        self.assertIsNone(AsrRunHook().get_root_runner(builder))
        builder.partial_resolve.assert_not_called()
        builder.resolve.assert_not_called()

    def test_ordinary_root_cannot_allocate_an_expanded_asr_runner(self) -> None:
        ordinary = _generate_ordinary_runner()
        runner = AsrLisaRunner(
            ordinary._runbook_builder,
            ordinary._runbook,
            0,
            {"asr_540_enabled": True},
        )
        with patch(
            "lisa.microsoft.testsuites.azure.asr_540_runner.AsrAzurePlatform"
        ) as platform, self.assertRaisesRegex(LisaException, "lifecycle root"):
            runner._load_platform()
        platform.assert_not_called()

    def test_expanded_asr_runbooks_recheck_mixing_and_transformers(self) -> None:
        root = object.__new__(RootRunner)
        builder = Mock()
        for filters, transformers in (
            ([{"type": "lisa"}], []),
            ([{"type": "asr_540"}, {"type": "lisa"}], []),
            ([{"type": "asr_540"}], [Mock()]),
        ):
            with self.subTest(filters=filters, transformers=transformers):
                builder.resolve.return_value.testcase_raw = filters
                builder.resolve.return_value.transformer = transformers
                with patch(
                    "lisa.microsoft.testsuites.azure.asr_540_runner.Factory"
                ) as factory, self.assertRaisesRegex(
                    LisaException, "mix runner|transformers"
                ):
                    next(root._generate_runners(builder, {}))
                factory.assert_not_called()

    def test_combinator_cannot_run_a_new_transformer_before_validation(self) -> None:
        root = object.__new__(RootRunner)
        root._log = Mock()
        builder = Mock()
        builder.raw_data = {"combinator": {}}
        builder.variables = {}
        builder.resolve.return_value.transformer = []
        builder.derive.return_value.resolve.return_value.transformer = [Mock()]
        root._runbook_builder = builder
        combinator = Mock()
        combinator.fetch.side_effect = [{}, None]
        with patch(
            "lisa.runner.Factory.create_by_runbook", return_value=combinator
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540_runner.transformer.run"
        ) as transform, self.assertRaisesRegex(
            LisaException, "transformers"
        ):
            list(root._fetch_runners())
        transform.assert_not_called()

    def test_combinator_expansion_grants_root_approval_only_to_asr(self) -> None:
        root = object.__new__(RootRunner)
        root._log = Mock()
        root._runners = []
        root._runner_count = 0
        builder = Mock()
        builder.raw_data = {"combinator": {}}
        builder.variables = {}
        builder.resolve.return_value.transformer = []
        builder.derive.return_value.resolve.return_value = Mock(
            transformer=[], testcase_raw=[{"type": "asr_540"}]
        )
        root._runbook_builder = builder
        variables = {
            "asr_540_enabled": VariableEntry(
                "asr_540_enabled", True, is_case_visible=True
            )
        }
        combinator = Mock()
        combinator.fetch.side_effect = [variables, None]
        with patch(
            "lisa.runner.Factory.create_by_runbook", return_value=combinator
        ), patch("lisa.runner.Factory.create_by_type_name") as create:
            self.assertEqual([create.return_value], list(root._fetch_runners()))
        builder.derive.assert_called_once_with(variables=variables)
        self.assertTrue(create.call_args.kwargs["approved_root"])
        self.assertEqual(
            {"asr_540_enabled": True}, create.call_args.kwargs["case_variables"]
        )
        create.return_value.initialize.assert_called_once()

    def test_platform_requires_explicit_case_visible_opt_in(self) -> None:
        for value in (None, False, "false", ""):
            runner = generate_runner()
            runner._case_variables = {} if value is None else {"asr_540_enabled": value}
            with patch(
                "lisa.microsoft.testsuites.azure.asr_540_runner.AsrAzurePlatform"
            ) as platform, self.assertRaisesRegex(LisaException, "case-visible"):
                runner._load_platform()
            platform.assert_not_called()

    def test_platform_rejects_empty_or_unrelated_case_selections(self) -> None:
        expected = "Asr540.verify_asr_540"
        for names in ([], ["Other.test"], [expected, "Other.test"], [expected]):
            with self.subTest(names=names):
                runner = generate_runner()
                runner._case_variables = {"asr_540_enabled": True}
                runner._runbook.platform[0].type = "asr_azure"
                runner.test_results = [
                    Mock(runtime_data=Mock(full_name=name)) for name in names
                ]
                with patch(
                    "lisa.microsoft.testsuites.azure.asr_540_runner.AsrAzurePlatform"
                ) as platform:
                    if names == [expected]:
                        runner._load_platform()
                        platform.assert_called_once()
                    else:
                        with self.assertRaisesRegex(
                            LisaException, "nonempty selection"
                        ):
                            runner._load_platform()
                        platform.assert_not_called()

    def test_real_runbook_factories_are_scoped_to_asr(self) -> None:
        script = textwrap.dedent(
            r"""
            from pathlib import Path
            from tempfile import TemporaryDirectory
            import yaml
            from selftests.azure.asr_540_test_data import runbook_data
            from lisa import commands, schema
            from lisa.parameter_parser.runbook import RunbookBuilder
            from lisa.platform_ import Platform
            from lisa.runner import BaseRunner, parse_testcase_filters
            from lisa.testselector import select_testcases
            from lisa.sut_orchestrator.azure.platform_ import AzurePlatform
            from lisa.util import plugin_manager
            from lisa.util.subclasses import Factory

            directory = TemporaryDirectory()
            path = Path(directory.name) / "asr.yml"
            data = runbook_data()
            data["variable"].append(
                {"name": "runner_type", "value": "asr_540"}
            )
            data["testcase"][0]["type"] = "$(runner_type)"
            path.write_text(yaml.safe_dump(data), encoding="utf-8")
            builder = RunbookBuilder.from_path(path, ["asr_540_enabled:true"])
            runbook = builder.resolve()
            runbook.testcase = parse_testcase_filters(runbook.testcase_raw)
            root = plugin_manager.hook.get_root_runner(builder=builder)
            assert root.__name__ == "AsrRootRunner"
            platforms = Factory(Platform)
            platform = platforms.create_by_runbook(runbook.platform[0])
            assert type(platform).__name__ == "AsrAzurePlatform"
            ordinary = platforms.create_by_runbook(schema.Platform(type="azure"))
            assert type(ordinary) is AzurePlatform
            runner = Factory(BaseRunner).create_by_type_name(
                "asr_540", runbook_builder=builder, runbook=runbook,
                index=0, case_variables={"asr_540_enabled": True},
                approved_root=True,
            )
            assert runner.test_result_type.__name__ == "AsrTestResult"
            runner.test_results = [
                runner.test_result_type(str(index), case)
                for index, case in enumerate(
                    select_testcases(filters=runbook.testcase)
                )
            ]
            assert type(runner._load_platform()).__name__ == "AsrAzurePlatform"
            builder.raw_data["testcase"] = [{"type": "lisa"}]
            assert plugin_manager.hook.get_root_runner(builder=builder) is None
            print("ASR extension wiring verified")
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("ASR extension wiring verified", result.stdout + result.stderr)


class RootRunnerCleanupTestCase(TestCase):
    def test_first_signal_in_nested_runner_close_defers_to_root_cleanup(self) -> None:
        script = textwrap.dedent(
            """
            import signal
            from unittest.mock import MagicMock, patch
            from lisa.microsoft.testsuites.azure.asr_540_runner import (
                AsrRootRunner, AsrLisaRunner, _cancel_on_sigint,
            )
            root = AsrRootRunner(MagicMock())
            root._log = MagicMock()
            first = object.__new__(AsrLisaRunner)
            events = []
            def close():
                signal.raise_signal(signal.SIGINT)
                events.append("first-after-signal")
            first._close_asr = close
            second = MagicMock(id="second")
            second.close.side_effect = lambda: events.append("second")
            root._runners = [first, second]
            with patch(
                "lisa.microsoft.testsuites.azure.asr_540_runner.flush_notifications"
            ), patch(
                "lisa.microsoft.testsuites.azure.asr_540_runner.transformer.run",
                side_effect=lambda *args: events.append("transformer"),
            ):
                try:
                    with _cancel_on_sigint():
                        root._cleanup()
                except KeyboardInterrupt:
                    pass
                else:
                    raise AssertionError("Deferred signal was not propagated")
            assert events == ["first-after-signal", "second", "transformer"], events
            assert root._runners == []
            print("Nested runner close verified")
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("Nested runner close verified", result.stdout + result.stderr)

    @patch("lisa.microsoft.testsuites.azure.asr_540_runner.transformer.run")
    @patch("lisa.microsoft.testsuites.azure.asr_540_runner.flush_notifications")
    def test_notifier_failure_preserves_close_errors_and_runs_transformers(
        self, flush: MagicMock, transform: MagicMock
    ) -> None:
        root = RootRunner(MagicMock())
        root._log = MagicMock()
        first = MagicMock(id="first")
        first.close.side_effect = LisaException("runner failure")
        root._runners = [first]
        flush.side_effect = LisaException("notifier failure")
        transform.side_effect = LisaException("transformer failure")
        with self.assertRaises(LisaException) as raised:
            root._cleanup()
        for message in ("runner failure", "notifier failure", "transformer failure"):
            self.assertIn(message, str(raised.exception))
        first.close.assert_called_once()
        transform.assert_called_once()
        self.assertEqual([], root._runners)

    def test_second_sigint_forces_teardown_even_across_nested_scopes(self) -> None:
        script = textwrap.dedent(
            """
            import signal, sys
            from lisa.microsoft.testsuites.azure.asr_540_runner import _cancel_on_sigint
            previous = signal.getsignal(signal.SIGINT)
            split = sys.argv[1] == "split"
            first_deferred = False
            second_deferred = False
            with _cancel_on_sigint():
                try:
                    with _cancel_on_sigint(defer=True):
                        signal.raise_signal(signal.SIGINT)
                        first_deferred = True
                        if not split:
                            signal.raise_signal(signal.SIGINT)
                            second_deferred = True
                except KeyboardInterrupt:
                    pass
                if split:
                    try:
                        with _cancel_on_sigint(defer=True):
                            signal.raise_signal(signal.SIGINT)
                            second_deferred = True
                    except KeyboardInterrupt:
                        pass
            assert first_deferred
            assert not second_deferred
            assert signal.getsignal(signal.SIGINT) == previous
            print("Second SIGINT verified")
            """
        )
        for mode in ("same", "split"):
            result = subprocess.run(
                [sys.executable, "-c", script, mode],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertIn("Second SIGINT verified", result.stdout + result.stderr)

    def test_sigint_during_teardown_finishes_all_cleanup_and_preserves_failure(
        self,
    ) -> None:
        script = textwrap.dedent(
            """
            import asyncio, signal, sys
            from unittest.mock import MagicMock, patch
            from lisa.microsoft.testsuites.azure.asr_540_runner import (
                AsrRootRunner as RootRunner,
            )
            from lisa.util import LisaException, constants
            root = RootRunner(MagicMock())
            root._log = MagicMock()
            root._runbook_builder.raw_data = {}
            root._runbook_builder._variables = {}
            original = LisaException("original") if sys.argv[1] == "failed" else None
            root._start_loop = MagicMock(side_effect=original)
            events = []
            def first_close():
                events.append("first")
                signal.raise_signal(signal.SIGINT)
                events.append("after-interrupt")
            first = MagicMock(id="first")
            first.close.side_effect = first_close
            second = MagicMock(id="second")
            second.close.side_effect = lambda: events.append("second")
            root._runners = [first, second]
            def transform(*args, **kwargs):
                if len(args) > 1 and args[1] == constants.TRANSFORMER_PHASE_CLEANUP:
                    events.append("transformer")
            previous = signal.getsignal(signal.SIGINT)
            with patch(
                "lisa.microsoft.testsuites.azure.asr_540_runner.transformer.run",
                side_effect=transform,
            ), patch(
                "lisa.microsoft.testsuites.azure.asr_540_runner.flush_notifications"
            ), patch(
                "lisa.microsoft.testsuites.azure.asr_540_runner.register_notifier"
            ):
                try:
                    asyncio.run(root.start())
                except BaseException as error:
                    if original:
                        assert error is original, error
                    else:
                        assert isinstance(error, KeyboardInterrupt), error
                else:
                    raise AssertionError("Expected failure was not propagated")
            expected = ["first", "after-interrupt", "second", "transformer"]
            assert events == expected, events
            assert root._runners == []
            assert signal.getsignal(signal.SIGINT) == previous
            first.close.assert_called_once()
            second.close.assert_called_once()
            print("SIGINT teardown verified")
            """
        )
        for state in ("successful", "failed"):
            result = subprocess.run(
                [sys.executable, "-c", script, state],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertIn("SIGINT teardown verified", result.stdout + result.stderr)

    @patch("lisa.microsoft.testsuites.azure.asr_540_runner.transformer.run")
    @patch("lisa.microsoft.testsuites.azure.asr_540_runner.flush_notifications")
    @patch("lisa.microsoft.testsuites.azure.asr_540_runner.notifier.notify")
    @patch("lisa.microsoft.testsuites.azure.asr_540_runner.set_global_task_manager")
    @patch("lisa.microsoft.testsuites.azure.asr_540_runner.TaskManager")
    def test_scheduler_records_close_error_and_finishes_other_runners(
        self,
        manager: MagicMock,
        global_manager: MagicMock,
        notify: MagicMock,
        flush: MagicMock,
        transform: MagicMock,
    ) -> None:
        root = RootRunner(MagicMock())
        root._log = MagicMock()
        root._max_concurrency = 2
        first = MagicMock(id="first", is_done=True)
        first.close.side_effect = LisaException("bootstrap delete failed")
        second = MagicMock(id="second", is_done=False)
        root._runners = [first, second]
        root._fetch_runners = MagicMock(return_value=iter([first, second]))

        def finish(runner: Any, task_manager: Any) -> bool:
            runner.is_done = True
            return False

        root._submit_runner_tasks = MagicMock(side_effect=finish)
        manager.__getitem__.return_value = manager
        manager.return_value.wait_worker.return_value = False
        manager.return_value.has_idle_worker.return_value = True
        root._start_loop()
        with self.assertRaisesRegex(LisaException, "Runner teardown failed.*first"):
            root._cleanup()
        first.close.assert_called_once()
        second.close.assert_called_once()
        self.assertEqual([], root._runners)
        transform.assert_called_once()

    def test_first_sigint_under_asyncio_cancels_before_teardown(self) -> None:
        script = textwrap.dedent(
            """
            import asyncio, signal, sys
            from unittest.mock import MagicMock, patch
            from lisa.microsoft.testsuites.azure.asr_540_runner import (
                AsrRootRunner as RootRunner,
            )
            from lisa.util import LisaException
            from lisa.util.parallel import (
                TaskManager, check_cancelled, set_global_task_manager
            )

            startup = sys.argv[1] == "startup"
            if not startup:
                manager = TaskManager(max_workers=1, callback=lambda result: None)
                set_global_task_manager(manager)
            root = RootRunner(MagicMock())
            root._log = MagicMock()
            root._runbook_builder.raw_data = {}
            root._runbook_builder._variables = {}
            mutations = []
            cleaned = []
            previous = signal.getsignal(signal.SIGINT)

            def schedule():
                if startup:
                    mutations.append("scheduler started after startup SIGINT")
                    return
                signal.raise_signal(signal.SIGINT)
                check_cancelled()
                mutations.append("unapproved continuation")

            def cleanup():
                if startup:
                    cleaned.append("cancelled")
                    return
                try:
                    check_cancelled()
                except LisaException:
                    cleaned.append("cancelled")
                else:
                    raise AssertionError("teardown did not observe cancellation")

            root._start_loop = schedule
            root._cleanup = cleanup
            def initialize(*args, **kwargs):
                if startup:
                    signal.raise_signal(signal.SIGINT)

            with patch(
                "lisa.microsoft.testsuites.azure.asr_540_runner.transformer.run",
                side_effect=initialize,
            ), patch(
                "lisa.microsoft.testsuites.azure.asr_540_runner.register_notifier"
            ):
                try:
                    asyncio.run(root.start())
                except (LisaException, KeyboardInterrupt, asyncio.CancelledError):
                    pass
                else:
                    raise AssertionError("SIGINT did not stop the scheduler")
            assert not mutations, mutations
            assert cleaned == ["cancelled"], cleaned
            assert signal.getsignal(signal.SIGINT) == previous
            print("SIGINT cancellation verified")
            """
        )
        for phase in ("startup", "scheduler"):
            with self.subTest(phase=phase):
                result = subprocess.run(
                    [sys.executable, "-c", script, phase],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(0, result.returncode, result.stdout + result.stderr)
                self.assertIn(
                    "SIGINT cancellation verified", result.stdout + result.stderr
                )

    def test_nonisolated_shutdown_preserves_existing_deletion_behavior(self) -> None:
        runner = _generate_ordinary_runner()
        runner.platform = MagicMock()
        runner.platform._azure_runbook.isolated_shared_resources = False
        runner.platform.runbook.keep_environment = "no"
        environment = MagicMock(is_in_use=True)
        runner.environments = [environment]
        runner._delete_environment_task = MagicMock()
        with patch(
            "lisa.microsoft.testsuites.azure.asr_540_runner.BaseRunner.close"
        ) as close:
            runner.close()
        runner._delete_environment_task.assert_called_once_with(environment, [])
        close.assert_called_once()
        self.assertEqual("no", runner.platform.runbook.keep_environment)

    def test_task_releases_environment_when_worker_raises(self) -> None:
        runner = generate_runner()
        for error in (LisaException("worker failed"), KeyboardInterrupt()):
            environment = MagicMock(is_in_use=True)
            with self.assertRaises(type(error)):
                runner._run_task(MagicMock(side_effect=error), environment, [])
            self.assertFalse(environment.is_in_use)

    @patch("lisa.microsoft.testsuites.azure.asr_540_runner.transformer.run")
    @patch("lisa.microsoft.testsuites.azure.asr_540_runner.flush_notifications")
    def test_initialization_failure_after_platform_allocation_is_closed(
        self, flush: MagicMock, transform: MagicMock
    ) -> None:
        root = object.__new__(RootRunner)
        root._runners = []
        root._runner_count = 0
        root._log = MagicMock()
        root._runbook_builder = MagicMock()
        root._runbook_builder.resolve.return_value.testcase_raw = [{"type": "asr_540"}]
        root._runbook_builder.resolve.return_value.transformer = []
        runner = generate_runner()
        platform = MagicMock()
        platform.type_name.return_value = "azure"
        platform.runbook.guest_enabled = False
        with patch(
            "lisa.microsoft.testsuites.azure.asr_540_runner."
            "Factory.create_by_type_name",
            return_value=runner,
        ), patch(
            "lisa.runners.lisa_runner.select_testcases",
            return_value=[],
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540_runner."
            "AsrLisaRunner._load_platform",
            return_value=platform,
        ), patch(
            "lisa.runners.lisa_runner.load_environments",
            side_effect=LisaException("two default nodes"),
        ), patch(
            "lisa.microsoft.testsuites.azure.asr_540_runner.notifier.notify"
        ):
            with self.assertRaisesRegex(LisaException, "two default nodes"):
                next(root._generate_runners(root._runbook_builder, {}))
            platform.initialize.assert_called_once()
            self.assertIn(runner, root._runners)
            root._cleanup()
        platform.cleanup.assert_called_once()

    def test_shutdown_retains_inflight_isolated_environment(self) -> None:
        runner = generate_runner()
        runner.platform = MagicMock()
        runner.platform._azure_runbook.isolated_shared_resources = True
        runner.platform.runbook.keep_environment = "failed"
        runner.environments = [MagicMock(is_in_use=True)]
        runner._delete_environment_task = MagicMock()
        with patch(
            "lisa.microsoft.testsuites.azure.asr_540_runner.BaseRunner.close"
        ) as close:
            runner.close()
        close.assert_not_called()
        self.assertEqual("always", runner.platform.runbook.keep_environment)
        runner._delete_environment_task.assert_not_called()
        runner.platform.cleanup.assert_called_once()

    @patch("lisa.microsoft.testsuites.azure.asr_540_runner.check_cancelled")
    def test_cancelled_idle_isolated_environment_is_retained(
        self, cancelled: MagicMock
    ) -> None:
        cancelled.side_effect = LisaException("Tasks are cancelled")
        for environments in ([], [MagicMock(is_in_use=False)]):
            runner = generate_runner()
            runner.platform = MagicMock()
            runner.platform._azure_runbook.isolated_shared_resources = True
            runner.platform.runbook.keep_environment = "failed"
            runner.environments = environments
            runner._delete_environment_task = MagicMock(
                side_effect=lambda *args, runner=runner: self.assertEqual(
                    "always", runner.platform.runbook.keep_environment
                )
            )
            runner.close()
            self.assertEqual("always", runner.platform.runbook.keep_environment)
            self.assertEqual(
                len(environments), runner._delete_environment_task.call_count
            )

    @patch("lisa.microsoft.testsuites.azure.asr_540_runner.cancel")
    @patch("lisa.microsoft.testsuites.azure.asr_540_runner.register_notifier")
    @patch("lisa.microsoft.testsuites.azure.asr_540_runner.transformer.run")
    def test_start_preserves_failure_and_cancels_before_failed_teardown(
        self, transform: MagicMock, register: MagicMock, cancel: MagicMock
    ) -> None:
        for failure in (
            None,
            KeyboardInterrupt("interrupted"),
            LisaException("original"),
        ):
            with self.subTest(failure=type(failure).__name__):
                root = RootRunner(MagicMock())
                root._log = MagicMock()
                root._runbook_builder.raw_data = {}
                root._runbook_builder._variables = {}
                root._start_loop = MagicMock(side_effect=failure)

                def fail_cleanup(failure: Optional[BaseException] = failure) -> None:
                    if failure:
                        cancel.assert_called_once()
                    else:
                        cancel.assert_not_called()
                    raise LisaException("teardown")

                root._cleanup = MagicMock(side_effect=fail_cleanup)
                expected = type(failure) if failure else LisaException
                with self.assertRaises(expected) as caught:
                    asyncio.run(root.start())
                if failure:
                    self.assertIs(failure, caught.exception)
                    root._log.error.assert_called_once_with(
                        "Additional teardown failure: teardown"
                    )
                else:
                    self.assertEqual("teardown", str(caught.exception))
                    root._log.error.assert_not_called()
                cancel.reset_mock()

    @patch("lisa.microsoft.testsuites.azure.asr_540_runner.transformer.run")
    @patch("lisa.microsoft.testsuites.azure.asr_540_runner.flush_notifications")
    def test_cleanup_continues_after_one_runner_close_fails(
        self, flush: MagicMock, transform: MagicMock
    ) -> None:
        root = object.__new__(RootRunner)
        first = MagicMock(id="first")
        first.close.side_effect = LisaException("bootstrap delete failed")
        second = MagicMock(id="second")
        root._runners = [first, second]
        root._log = MagicMock()
        root._runbook_builder = MagicMock()
        with self.assertRaisesRegex(LisaException, "Runner teardown failed.*first"):
            root._cleanup()
        first.close.assert_called_once()
        second.close.assert_called_once()
        root._log.warning.assert_called_once()
        flush.assert_called_once()
        transform.assert_called_once()
