# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import asyncio
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Optional, Union, cast
from unittest import TestCase
from unittest.mock import MagicMock, patch

import lisa
from lisa import (
    LisaException,
    ResourceAwaitableException,
    constants,
    schema,
    search_space,
)
from lisa.environment import EnvironmentSpace, EnvironmentStatus, load_environments
from lisa.messages import TestResultMessage, TestStatus
from lisa.notifier import _notifiers, flush_notifications, register_notifier
from lisa.parameter_parser.runbook import RunbookBuilder
from lisa.runner import RootRunner, RunnerResult
from lisa.runners.lisa_runner import LisaRunner
from lisa.testsuite import TestResult, simple_requirement
from lisa.util.parallel import Task
from selftests import test_platform, test_testsuite
from selftests.test_environment import generate_runbook as generate_env_runbook


def generate_runner(
    env_runbook: Optional[schema.EnvironmentRoot] = None,
    case_use_new_env: bool = False,
    times: int = 1,
    retry: int = 0,
    platform_schema: Optional[test_platform.MockPlatformSchema] = None,
) -> LisaRunner:
    platform_runbook = schema.Platform(
        type=constants.PLATFORM_MOCK, admin_password="do-not-use"
    )
    if platform_schema:
        platform_runbook.extended_schemas = {
            constants.PLATFORM_MOCK: platform_schema.to_dict()  # type:ignore
        }
    runbook = schema.Runbook(
        platform=[platform_runbook],
    )
    runbook.testcase = [
        schema.TestCase(
            criteria=schema.Criteria(priority=[0, 1, 2]),
            use_new_environment=case_use_new_env,
            times=times,
            retry=retry,
        )
    ]
    runbook.wait_resource_timeout = 0
    if env_runbook:
        runbook.environment = env_runbook
    runner = LisaRunner(RunbookBuilder(Path("mock_runbook.yml")), runbook, 0, {})

    return runner


class RootRunnerCleanupTestCase(TestCase):
    @patch("lisa.runner.transformer.run")
    @patch("lisa.runner.flush_notifications")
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
            from lisa.runner import _cancel_on_sigint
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
            from lisa.runner import RootRunner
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
            with patch("lisa.runner.transformer.run", side_effect=transform), patch(
                "lisa.runner.flush_notifications"
            ), patch("lisa.runner.register_notifier"):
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

    @patch("lisa.runner.transformer.run")
    @patch("lisa.runner.flush_notifications")
    @patch("lisa.runner.notifier.notify")
    @patch("lisa.runner.set_global_task_manager")
    @patch("lisa.runner.TaskManager")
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
            from lisa.runner import RootRunner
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

            with patch("lisa.runner.transformer.run", side_effect=initialize), patch(
                "lisa.runner.register_notifier"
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
        runner = generate_runner()
        runner.platform = MagicMock()
        runner.platform._azure_runbook.isolated_shared_resources = False
        runner.platform.runbook.keep_environment = "no"
        environment = MagicMock(is_in_use=True)
        runner.environments = [environment]
        runner._delete_environment_task = MagicMock()
        with patch("lisa.runners.lisa_runner.BaseRunner.close") as close:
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

    @patch("lisa.runner.transformer.run")
    @patch("lisa.runner.flush_notifications")
    def test_initialization_failure_after_platform_allocation_is_closed(
        self, flush: MagicMock, transform: MagicMock
    ) -> None:
        root = object.__new__(RootRunner)
        root._runners = []
        root._runner_count = 0
        root._log = MagicMock()
        root._runbook_builder = MagicMock()
        root._runbook_builder.resolve.return_value.testcase_raw = [{"type": "lisa"}]
        runner = generate_runner()
        platform = MagicMock()
        platform.type_name.return_value = "azure"
        platform.runbook.guest_enabled = False
        with patch(
            "lisa.runner.Factory.create_by_type_name", return_value=runner
        ), patch("lisa.runners.lisa_runner.select_testcases", return_value=[]), patch(
            "lisa.runners.lisa_runner.load_platform", return_value=platform
        ), patch(
            "lisa.runners.lisa_runner.load_environments",
            side_effect=LisaException("two default nodes"),
        ), patch(
            "lisa.runners.lisa_runner.notifier.notify"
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
        with patch("lisa.runners.lisa_runner.BaseRunner.close") as close:
            runner.close()
        close.assert_not_called()
        self.assertEqual("always", runner.platform.runbook.keep_environment)
        runner._delete_environment_task.assert_not_called()
        runner.platform.cleanup.assert_called_once()

    @patch("lisa.runners.lisa_runner.check_cancelled")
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

    @patch("lisa.runner.cancel")
    @patch("lisa.runner.register_notifier")
    @patch("lisa.runner.transformer.run")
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

    @patch("lisa.runner.transformer.run")
    @patch("lisa.runner.flush_notifications")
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


class RunnerConnectionTestCase(TestCase):
    def _run_case(
        self,
        status: EnvironmentStatus,
        accessible: bool = True,
        case_status: TestStatus = TestStatus.PASSED,
    ) -> Any:
        runner = object.__new__(LisaRunner)
        runner._log = MagicMock()
        runner._guest_enabled = False
        runner.platform = MagicMock()
        runner.platform.runbook.keep_environment = "no"
        environment = MagicMock()
        environment.status = status
        environment.is_dirty = False
        environment.nodes.test_connections.return_value = accessible
        result = MagicMock()
        result.status = case_status
        result.retried_times = 0
        result.runtime_data.retry = 0
        with patch(
            "lisa.runners.lisa_runner.is_unittest", return_value=False
        ), patch.object(runner, "_delete_environment_task"):
            runner._run_test_task(environment, [result], {})
        return environment

    def test_deployed_case_does_not_probe_guest_after_completion(self) -> None:
        environment = self._run_case(EnvironmentStatus.Deployed)
        environment.nodes.test_connections.assert_not_called()
        environment.nodes.check_kernel_panics.assert_not_called()

    def test_connected_case_still_probes_guest_after_completion(self) -> None:
        environment = self._run_case(EnvironmentStatus.Connected)
        environment.nodes.test_connections.assert_called_once()

    def test_failed_deployed_case_does_not_probe_guest(self) -> None:
        environment = self._run_case(
            EnvironmentStatus.Deployed, case_status=TestStatus.FAILED
        )
        environment.nodes.test_connections.assert_not_called()

    def test_inaccessible_connected_case_is_still_marked_bad(self) -> None:
        environment = self._run_case(EnvironmentStatus.Connected, accessible=False)
        self.assertEqual(EnvironmentStatus.Bad, environment.status)
        environment.nodes.check_kernel_panics.assert_called_once()


class RunnerTestCase(TestCase):
    __skipped_no_env = "no available environment"

    def setUp(self) -> None:
        lisa.environment._global_environment_id = 0
        test_testsuite.cleanup_cases_metadata()  # Clear any globally-registered cases

    def tearDown(self) -> None:
        test_testsuite.cleanup_cases_metadata()  # Necessary side effects!
        flush_notifications()

    def test_merge_req_create_on_new(self) -> None:
        # if no predefined envs, can generate from requirement
        env_runbook = generate_env_runbook(is_single_env=False)
        envs = load_environments(env_runbook)
        self.assertListEqual(
            [],
            [x for x in envs],
        )
        runner = generate_runner(None)
        test_results = test_testsuite.generate_cases_result()
        runner._merge_test_requirements(
            test_results=test_results,
            existing_environments=envs,
            platform_type=constants.PLATFORM_MOCK,
        )
        # 3 cases create 3 environments.
        self.assertListEqual(
            ["generated_0", "generated_1", "generated_2"],
            list(envs),
        )
        self.verify_test_results(
            expected_test_order=["mock_ut1", "mock_ut2", "mock_ut3"],
            expected_envs=["", "", ""],
            expected_status=[TestStatus.QUEUED, TestStatus.QUEUED, TestStatus.QUEUED],
            expected_message=["", "", ""],
            test_results=test_results,
        )

    def test_merge_req_guest_enabled_uses_platform_requirement(self) -> None:
        envs = load_environments(None)
        runner = generate_runner(None)
        platform = test_platform.generate_platform()
        platform.runbook.guest_enabled = True
        platform.runbook.requirement = {"node_count": 1, "core_count": 4}
        runner.platform = platform
        runner._guest_enabled = True

        test_results = test_testsuite.generate_cases_result()
        runner._merge_test_requirements(
            test_results=test_results,
            existing_environments=envs,
            platform_type=constants.PLATFORM_MOCK,
        )

        first_env = next(iter(envs.values()))
        assert first_env.runbook.nodes_requirement
        self.assertEqual(1, len(first_env.runbook.nodes_requirement))
        self.assertEqual(4, first_env.runbook.nodes_requirement[0].core_count)

        test_environment = test_results[0].runtime_data.requirement.environment
        assert test_environment
        self.assertEqual(2, len(test_environment.nodes))

    def test_merge_req_platform_features_do_not_bleed_between_nodes(self) -> None:
        runner = generate_runner(None)
        test_result = test_testsuite.generate_cases_result()[0]
        platform_requirement = schema.NodeSpace()
        platform_requirement.features = search_space.SetSpace[schema.FeatureSettings](
            True, [schema.FeatureSettings.create("PlatformFeature")]
        )
        environment_requirement = EnvironmentSpace(
            nodes=[
                schema.NodeSpace(),
                schema.NodeSpace(),
            ]
        )
        environment_requirement.nodes[0].features = search_space.SetSpace[
            schema.FeatureSettings
        ](True, [schema.FeatureSettings.create("NodeOneFeature")])
        environment_requirement.nodes[1].features = search_space.SetSpace[
            schema.FeatureSettings
        ](True, [schema.FeatureSettings.create("NodeTwoFeature")])

        runner._merge_platform_requirement(
            environment_requirement,
            platform_requirement,
            test_result,
        )

        node_features = [
            {feature.type for feature in node.features or []}
            for node in environment_requirement.nodes
        ]
        self.assertEqual(
            [
                {"PlatformFeature", "NodeOneFeature"},
                {"PlatformFeature", "NodeTwoFeature"},
            ],
            node_features,
        )

    def test_deploy_environment_empty_results_still_cleans_up(self) -> None:
        runner = generate_runner(None)
        environment = cast(Any, MagicMock())

        with patch.object(runner, "_need_retry", return_value=False), patch.object(
            runner, "_delete_environment_task"
        ) as delete_environment_task:
            with self.assertRaises(IndexError):
                runner._deploy_environment_task(environment, [])

        delete_environment_task.assert_called_once_with(
            environment=environment, test_results=[]
        )

    def test_resource_awaitable_retry_cleans_up_before_reset(self) -> None:
        runner = generate_runner(None)
        runner.platform = MagicMock()
        runner.platform.deploy_environment.side_effect = ResourceAwaitableException(
            "vm size"
        )
        environment = cast(Any, MagicMock())
        environment.status = EnvironmentStatus.Prepared
        test_result = MagicMock()

        with patch.object(runner, "_need_retry", return_value=True), patch.object(
            runner, "_is_awaitable_timeout", return_value=False
        ), patch.object(runner, "_delete_environment_task") as delete_environment_task:
            runner._deploy_environment_task(environment, [test_result])

        delete_environment_task.assert_called_once_with(
            environment=environment, test_results=[]
        )
        self.assertEqual(EnvironmentStatus.New, environment.status)

    def test_merge_req(self) -> None:
        # each test case will create an environment candidate.
        env_runbook = generate_env_runbook(remote=True)
        envs = load_environments(env_runbook)
        self.assertListEqual(
            ["customized_0"],
            list(envs),
        )
        runner = generate_runner(env_runbook)

        test_results = test_testsuite.generate_cases_result()
        runner._merge_test_requirements(
            test_results=test_results,
            existing_environments=envs,
            platform_type=constants.PLATFORM_MOCK,
        )
        self.assertListEqual(
            ["customized_0", "generated_1", "generated_2", "generated_3"],
            list(envs),
        )
        self.assertListEqual(
            [
                TestStatus.QUEUED,
                TestStatus.QUEUED,
                TestStatus.QUEUED,
            ],
            [x.status for x in test_results],
        )

    def test_merge_req_create_on_use_new(self) -> None:
        # same runbook as test_merge_req_run_not_create_on_equal
        # but all 3 cases asks a new env, so create 3 envs
        # note, when running cases, predefined env will be treat as a new env.
        env_runbook = generate_env_runbook(remote=True)
        envs = load_environments(env_runbook)
        self.assertListEqual(
            ["customized_0"],
            list(envs),
        )
        runner = generate_runner(env_runbook)

        test_results = test_testsuite.generate_cases_result()
        for test_result in test_results:
            test_result.runtime_data.use_new_environment = True
        runner._merge_test_requirements(
            test_results=test_results,
            existing_environments=envs,
            platform_type=constants.PLATFORM_MOCK,
        )
        # All 3 cases needed a new environment, so it created 3.
        self.assertListEqual(
            ["customized_0", "generated_1", "generated_2", "generated_3"],
            list(envs),
        )
        self.verify_test_results(
            expected_test_order=["mock_ut1", "mock_ut2", "mock_ut3"],
            expected_envs=["", "", ""],
            expected_status=[TestStatus.QUEUED, TestStatus.QUEUED, TestStatus.QUEUED],
            expected_message=["", "", ""],
            test_results=test_results,
        )

    def test_merge_req_all_generated(self) -> None:
        # force to use existing env, not to create new.
        # this case doesn't provide predefined env, but no case skipped on this stage.
        env_runbook = generate_env_runbook(is_single_env=False)
        envs = load_environments(env_runbook)
        self.assertListEqual(
            [],
            list(envs),
        )
        runner = generate_runner(None)
        test_results = test_testsuite.generate_cases_result()
        runner._merge_test_requirements(
            test_results=test_results,
            existing_environments=envs,
            platform_type=constants.PLATFORM_MOCK,
        )
        self.assertListEqual(
            ["generated_0", "generated_1", "generated_2"],
            list(envs),
        )

        self.verify_test_results(
            expected_test_order=["mock_ut1", "mock_ut2", "mock_ut3"],
            expected_envs=["", "", ""],
            expected_status=[
                TestStatus.QUEUED,
                TestStatus.QUEUED,
                TestStatus.QUEUED,
            ],
            expected_message=["", "", ""],
            test_results=test_results,
        )

    def test_merge_req_platform_type_checked(self) -> None:
        # check if current platform supported,
        # for example, some case run on azure only.
        # platform check happens in runner, so this case is here
        # a simple check is enough. More covered by search_space.SetSpace
        env_runbook = generate_env_runbook(is_single_env=False)
        envs = load_environments(env_runbook)
        self.assertListEqual(
            [],
            list(envs),
        )
        runner = generate_runner(None)
        test_results = test_testsuite.generate_cases_result()
        for test_result in test_results:
            metadata = test_result.runtime_data.metadata
            metadata.requirement = simple_requirement(
                supported_platform_type=["does-not-exist"]
            )
        runner._merge_test_requirements(
            test_results=test_results,
            existing_environments=envs,
            platform_type=constants.PLATFORM_MOCK,
        )
        platform_unsupported = "requires ["
        self.verify_test_results(
            expected_test_order=["mock_ut1", "mock_ut2", "mock_ut3"],
            expected_envs=["", "", ""],
            expected_status=[
                TestStatus.SKIPPED,
                TestStatus.SKIPPED,
                TestStatus.SKIPPED,
            ],
            expected_message=[
                platform_unsupported,
                platform_unsupported,
                platform_unsupported,
            ],
            test_results=test_results,
        )

    def test_merge_req_guest_platform_type_checked(self) -> None:
        envs = load_environments(None)
        runner = generate_runner(None)
        platform = test_platform.generate_platform()
        platform.runbook.guest_enabled = True
        platform.runbook.guests = [SimpleNamespace(type="guest-platform")]
        runner.platform = platform
        runner._guest_enabled = True

        test_results = test_testsuite.generate_cases_result()
        for test_result in test_results:
            metadata = test_result.runtime_data.metadata
            metadata.requirement = simple_requirement(
                supported_platform_type=["guest-platform"]
            )

        runner._merge_test_requirements(
            test_results=test_results,
            existing_environments=envs,
            platform_type=constants.PLATFORM_MOCK,
        )

        self.verify_test_results(
            expected_test_order=["mock_ut1", "mock_ut2", "mock_ut3"],
            expected_envs=["", "", ""],
            expected_status=[TestStatus.QUEUED, TestStatus.QUEUED, TestStatus.QUEUED],
            expected_message=["", "", ""],
            test_results=test_results,
        )

    def test_fit_a_predefined_env(self) -> None:
        # predefined env can run case in below condition.
        # 1. with predefined env of 1 simple node, so ut2 don't need a new env
        # 2. ut3 need 8 cores, and predefined env target to meet all core requirement,
        #    so it can run any case with core requirements.
        test_testsuite.generate_cases_metadata()
        env_runbook = generate_env_runbook(is_single_env=True, remote=True)
        runner = generate_runner(env_runbook)
        test_results = self._run_all_tests(runner)

        self.verify_env_results(
            expected_prepared=["customized_0"],
            expected_deployed_envs=["customized_0"],
            expected_deleted_envs=["customized_0"],
            runner=runner,
        )

        self.verify_test_results(
            expected_test_order=["mock_ut1", "mock_ut2", "mock_ut3"],
            expected_envs=["", "customized_0", "customized_0"],
            expected_status=[TestStatus.SKIPPED, TestStatus.PASSED, TestStatus.PASSED],
            expected_message=[self.__skipped_no_env, "", ""],
            test_results=test_results,
        )

    def test_fit_a_bigger_env(self) -> None:
        # similar with test_fit_a_predefined_env, but predefined 2 nodes,
        # it doesn't equal to any case req, but reusable for all cases.

        test_testsuite.generate_cases_metadata()
        env_runbook = generate_env_runbook(is_single_env=True, local=True, remote=True)
        runner = generate_runner(env_runbook)
        test_results = self._run_all_tests(runner)

        self.verify_env_results(
            expected_prepared=["customized_0"],
            expected_deployed_envs=["customized_0"],
            expected_deleted_envs=["customized_0"],
            runner=runner,
        )
        self.verify_test_results(
            expected_test_order=["mock_ut1", "mock_ut2", "mock_ut3"],
            expected_envs=["customized_0", "customized_0", "customized_0"],
            expected_status=[TestStatus.PASSED, TestStatus.PASSED, TestStatus.PASSED],
            expected_message=["", "", ""],
            test_results=test_results,
        )

    def test_case_new_env_run_only_1_needed_customized(self) -> None:
        # same predefined env as test_fit_a_bigger_env,
        # but all case want to run on a new env
        test_testsuite.generate_cases_metadata()
        env_runbook = generate_env_runbook(is_single_env=True, local=True, remote=True)
        runner = generate_runner(env_runbook, case_use_new_env=True)
        test_results = self._run_all_tests(runner)

        self.verify_env_results(
            expected_prepared=["customized_0"],
            expected_deployed_envs=["customized_0"],
            expected_deleted_envs=["customized_0"],
            runner=runner,
        )
        self.verify_test_results(
            expected_test_order=["mock_ut1", "mock_ut2", "mock_ut3"],
            expected_envs=["customized_0", "", ""],
            expected_status=[TestStatus.PASSED, TestStatus.SKIPPED, TestStatus.SKIPPED],
            expected_message=["", self.__skipped_no_env, self.__skipped_no_env],
            test_results=test_results,
        )

    def test_case_new_env_run_only_1_needed_generated(self) -> None:
        # same predefined env as test_fit_a_bigger_env,
        # but all case want to run on a new env
        test_testsuite.generate_cases_metadata()
        env_runbook = generate_env_runbook()
        runner = generate_runner(env_runbook, case_use_new_env=True, times=2)
        test_results = self._run_all_tests(runner)

        self.verify_env_results(
            expected_prepared=[
                "generated_0",
                "generated_1",
                "generated_2",
                "generated_3",
                "generated_4",
                "generated_5",
            ],
            expected_deployed_envs=[
                "generated_0",
                "generated_1",
                "generated_2",
                "generated_3",
                "generated_4",
                "generated_5",
            ],
            expected_deleted_envs=[
                "generated_0",
                "generated_1",
                "generated_2",
                "generated_3",
                "generated_4",
                "generated_5",
            ],
            runner=runner,
        )
        self.verify_test_results(
            expected_test_order=[
                "mock_ut1",
                "mock_ut1",
                "mock_ut2",
                "mock_ut2",
                "mock_ut3",
                "mock_ut3",
            ],
            expected_envs=[
                "generated_0",
                "generated_1",
                "generated_2",
                "generated_3",
                "generated_4",
                "generated_5",
            ],
            expected_status=[
                TestStatus.PASSED,
                TestStatus.PASSED,
                TestStatus.PASSED,
                TestStatus.PASSED,
                TestStatus.PASSED,
                TestStatus.PASSED,
            ],
            expected_message=["", "", "", "", "", ""],
            test_results=test_results,
        )

    def test_no_needed_env(self) -> None:
        # two 1 node env predefined, but only customized_0 go to deploy
        # no cases assigned to customized_1, as fit cases run on customized_0 already

        test_testsuite.generate_cases_metadata()
        env_runbook = generate_env_runbook(local=True, remote=True)
        runner = generate_runner(env_runbook)
        test_results = self._run_all_tests(runner)

        self.verify_env_results(
            expected_prepared=[
                "customized_0",
                "customized_1",
            ],
            expected_deployed_envs=["customized_0"],
            expected_deleted_envs=["customized_0"],
            runner=runner,
        )

        self.verify_test_results(
            expected_test_order=["mock_ut1", "mock_ut2", "mock_ut3"],
            expected_envs=["", "customized_0", "customized_0"],
            expected_status=[TestStatus.SKIPPED, TestStatus.PASSED, TestStatus.PASSED],
            expected_message=[self.__skipped_no_env, "", ""],
            test_results=test_results,
        )

    def test_deploy_no_more_resource(self) -> None:
        # platform may see no more resource, like no azure quota.
        # cases skipped due to this.
        # In future, will add retry on wait more resource.
        platform_schema = test_platform.MockPlatformSchema()
        platform_schema.wait_more_resource_error = True
        test_testsuite.generate_cases_metadata()
        env_runbook = generate_env_runbook(is_single_env=True, local=True)
        runner = generate_runner(env_runbook, platform_schema=platform_schema)
        test_results = self._run_all_tests(runner)

        self.verify_env_results(
            expected_prepared=["customized_0"],
            expected_deployed_envs=[],
            expected_deleted_envs=["customized_0"],
            runner=runner,
        )
        no_awaitable_resource_message = "deployment skipped: awaitable resource"
        no_more_resource_message = "no available environment"
        self.verify_test_results(
            expected_test_order=["mock_ut1", "mock_ut2", "mock_ut3"],
            expected_envs=["", "customized_0", ""],
            expected_status=[
                TestStatus.SKIPPED,
                TestStatus.SKIPPED,
                TestStatus.SKIPPED,
            ],
            expected_message=[
                no_more_resource_message,
                no_awaitable_resource_message,
                no_more_resource_message,
            ],
            test_results=test_results,
        )

    def test_failed_on_before_case_failure(self) -> None:
        # First two tests were failed because the setup is made to fail.
        test_testsuite.fail_on_before_case = True
        try:
            test_testsuite.generate_cases_metadata()
            env_runbook = generate_env_runbook(
                is_single_env=True, local=True, remote=True
            )
            runner = generate_runner(env_runbook)
            test_results = self._run_all_tests(runner)

            self.verify_env_results(
                expected_prepared=["customized_0"],
                expected_deployed_envs=["customized_0"],
                expected_deleted_envs=["customized_0"],
                runner=runner,
            )

            before_case_failed = "before_case failed. "
            self.verify_test_results(
                expected_test_order=["mock_ut1", "mock_ut2", "mock_ut3"],
                expected_envs=["customized_0", "customized_0", "customized_0"],
                expected_status=[
                    TestStatus.FAILED,
                    TestStatus.FAILED,
                    TestStatus.PASSED,
                ],
                expected_message=[before_case_failed, before_case_failed, ""],
                test_results=test_results,
            )
        finally:
            test_testsuite.fail_on_before_case = False

    def test_env_failed_not_prepared_env(self) -> None:
        # test env not prepared, so test cases cannot find an env to run
        platform_schema = test_platform.MockPlatformSchema()
        platform_schema.return_prepared = False
        test_testsuite.generate_cases_metadata()
        runner = generate_runner(None, platform_schema=platform_schema)

        test_results = self._run_all_tests(runner)

        self.verify_env_results(
            expected_prepared=[
                "generated_0",
                "generated_1",
                "generated_2",
            ],
            expected_deployed_envs=[],
            expected_deleted_envs=[],
            runner=runner,
        )

        no_available_env = (
            "deployment failed. LisaException: no capability found for environment: "
        )
        self.verify_test_results(
            expected_test_order=["mock_ut1", "mock_ut2", "mock_ut3"],
            expected_envs=[
                "generated_0",
                "generated_1",
                "generated_2",
            ],
            expected_status=[
                TestStatus.FAILED,
                TestStatus.FAILED,
                TestStatus.FAILED,
            ],
            expected_message=[
                no_available_env,
                no_available_env,
                no_available_env,
            ],
            test_results=test_results,
        )

    def test_env_failed_more_failed_env_on_prepare(self) -> None:
        # test env not prepared, so test cases cannot find an env to run
        platform_schema = test_platform.MockPlatformSchema()
        platform_schema.return_prepared = False
        env_runbook = generate_env_runbook(is_single_env=True, local=True, remote=True)
        runner = generate_runner(env_runbook, platform_schema=platform_schema)

        with self.assertRaises(LisaException) as cm:
            _ = self._run_all_tests(runner)
        self.assertIn(
            "There are no remaining test results to run, ",
            str(cm.exception),
        )

    def test_env_deploy_failed(self) -> None:
        # env prepared, but deployment failed, so cases failed
        platform_schema = test_platform.MockPlatformSchema()
        platform_schema.deployed_status = EnvironmentStatus.Prepared
        test_testsuite.generate_cases_metadata()
        env_runbook = generate_env_runbook()
        runner = generate_runner(env_runbook, platform_schema=platform_schema)
        test_results = self._run_all_tests(runner)

        self.verify_env_results(
            expected_prepared=[
                "generated_0",
                "generated_1",
                "generated_2",
            ],
            expected_deployed_envs=[
                "generated_0",
                "generated_1",
                "generated_2",
            ],
            expected_deleted_envs=[
                "generated_0",
                "generated_1",
                "generated_2",
            ],
            runner=runner,
        )
        no_available_env = (
            "deployment failed. LisaException: "
            "expected status is EnvironmentStatus.Prepared"
        )
        self.verify_test_results(
            expected_test_order=["mock_ut1", "mock_ut2", "mock_ut3"],
            expected_envs=["generated_0", "generated_1", "generated_2"],
            expected_status=[
                TestStatus.FAILED,
                TestStatus.FAILED,
                TestStatus.FAILED,
            ],
            expected_message=[no_available_env, no_available_env, no_available_env],
            test_results=test_results,
        )

    def test_env_retry(self) -> None:
        # env prepared, but deployment failed, so cases failed
        platform_schema = test_platform.MockPlatformSchema()

        test_testsuite.generate_cases_metadata()
        test_testsuite.retry_failed_count = 1
        env_runbook = generate_env_runbook()
        runner = generate_runner(env_runbook, platform_schema=platform_schema, retry=2)
        test_result_messages = self._run_all_tests(runner)

        self.verify_env_results(
            expected_prepared=[
                "generated_0",
                "generated_1",
                "generated_2",
                "generated_0",
            ],
            expected_deployed_envs=[
                "generated_0",
                "generated_0",
                "generated_2",
            ],
            expected_deleted_envs=[
                "generated_0",
                "generated_0",
                "generated_2",
            ],
            runner=runner,
        )
        self.verify_test_results(
            expected_test_order=["mock_ut1", "mock_ut2", "mock_ut3"],
            expected_envs=["generated_0", "generated_0", "generated_2"],
            expected_status=[
                TestStatus.PASSED,
                TestStatus.PASSED,
                TestStatus.PASSED,
            ],
            expected_message=["", "", ""],
            test_results=test_result_messages,
        )

    def test_env_skipped_no_case(self) -> None:
        # no case found, as not call generate_case_metadata
        # in this case, not deploy any env
        env_runbook = generate_env_runbook(is_single_env=True, remote=True)
        runner = generate_runner(env_runbook)
        test_results = self._run_all_tests(runner)

        # still prepare predefined, but not deploy
        self.verify_env_results(
            expected_prepared=["customized_0"],
            expected_deployed_envs=[],
            expected_deleted_envs=[],
            runner=runner,
        )
        self.verify_test_results(
            expected_test_order=[],
            expected_envs=[],
            expected_status=[],
            expected_message=[],
            test_results=test_results,
        )

    def test_env_retry_on_deployment_fail(self) -> None:
        # retry when fail to deploy
        platform_schema = test_platform.MockPlatformSchema(deploy_success=False)
        test_testsuite.generate_cases_metadata()
        env_runbook = generate_env_runbook()
        env_runbook.retry = 2
        runner = generate_runner(env_runbook, platform_schema=platform_schema)
        test_result_messages = self._run_all_tests(runner)
        deployment_failure = "deployment failed. LisaException: mock deploy failed"
        self.verify_env_results(
            expected_prepared=[
                "generated_0",
                "generated_1",
                "generated_2",
                "generated_0",
                "generated_0",
                "generated_1",
                "generated_1",
                "generated_2",
                "generated_2",
            ],
            expected_deployed_envs=[],
            # Each environment is deleted once per failed deployment attempt:
            # the initial attempt plus `env_runbook.retry` retries.
            expected_deleted_envs=(
                ["generated_0"] * (env_runbook.retry + 1)
                + ["generated_1"] * (env_runbook.retry + 1)
                + ["generated_2"] * (env_runbook.retry + 1)
            ),
            runner=runner,
        )
        self.verify_test_results(
            expected_test_order=["mock_ut1", "mock_ut2", "mock_ut3"],
            expected_envs=["generated_0", "generated_1", "generated_2"],
            expected_status=[
                TestStatus.FAILED,
                TestStatus.FAILED,
                TestStatus.FAILED,
            ],
            expected_message=[
                deployment_failure,
                deployment_failure,
                deployment_failure,
            ],
            test_results=test_result_messages,
        )

    def verify_test_results(
        self,
        expected_test_order: List[str],
        expected_envs: List[str],
        expected_status: List[TestStatus],
        expected_message: List[str],
        test_results: Union[List[TestResultMessage], List[TestResult]],
    ) -> None:
        test_names: List[str] = []
        env_names: List[str] = []
        for test_result in test_results:
            if isinstance(test_result, TestResult):
                test_names.append(test_result.runtime_data.metadata.name)
                env_names.append(
                    test_result.environment.name
                    if test_result.environment is not None
                    else ""
                )
            else:
                assert isinstance(test_result, TestResultMessage)
                test_names.append(test_result.full_name.split(".")[1])
                env_names.append(test_result.information.get("environment", ""))
        self.assertListEqual(
            expected_test_order,
            test_names,
            "test order inconsistent",
        )
        self.assertListEqual(
            expected_envs,
            env_names,
            "test env inconsistent",
        )
        self.assertListEqual(
            expected_status,
            [x.status for x in test_results],
            "test result inconsistent",
        )
        # compare it's begin with
        actual_messages = [
            test_results[index].message[: len(expected)]
            for index, expected in enumerate(expected_message)
        ]
        self.assertListEqual(
            expected_message,
            actual_messages,
            "test message inconsistent",
        )

    def verify_env_results(
        self,
        expected_prepared: List[str],
        expected_deployed_envs: List[str],
        expected_deleted_envs: List[str],
        runner: LisaRunner,
    ) -> None:
        platform = cast(test_platform.MockPlatform, runner.platform)
        platform_test_data = platform.test_data

        self.assertListEqual(
            expected_prepared,
            list(platform_test_data.prepared_envs),
            "prepared envs inconsistent",
        )
        self.assertListEqual(
            expected_deployed_envs,
            list(platform_test_data.deployed_envs),
            "deployed envs inconsistent",
        )
        self.assertListEqual(
            expected_deleted_envs,
            list(platform_test_data.deleted_envs),
            "deleted envs inconsistent",
        )

    def _run_all_tests(self, runner: LisaRunner) -> List[TestResultMessage]:
        results_collector = RunnerResult(schema.Notifier())
        register_notifier(results_collector)

        try:
            runner.initialize()

            while not runner.is_done:
                task = runner.fetch_task()
                if task:
                    if isinstance(task, Task):
                        task()
        finally:
            # wait for all test result messages to be processed in the current
            # test case.
            flush_notifications()

        runner.close()
        _notifiers.clear()

        return [x for x in results_collector.results.values()]
