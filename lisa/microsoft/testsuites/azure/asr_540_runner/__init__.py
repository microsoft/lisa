# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import copy
import signal
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import current_thread, main_thread
from typing import Any, Callable, Dict, Iterator, List, Optional, Type

from dataclasses_json import dataclass_json

from lisa import messages, notifier, schema, transformer
from lisa.action import Action
from lisa.combinator import Combinator
from lisa.environment import Environment
from lisa.messages import TestResultMessageBase, TestStatus
from lisa.microsoft.testsuites.azure.asr_540_platform import ASR_AZURE, AsrAzurePlatform
from lisa.microsoft.testsuites.azure.asr_540_result import AsrTestResult
from lisa.notifier import flush_notifications, register_notifier
from lisa.parameter_parser.runbook import RunbookBuilder
from lisa.platform_ import Platform
from lisa.runner import (
    BaseRunner,
    RootRunner,
    RunnerResult,
    parse_testcase_filters,
    print_results,
)
from lisa.runners.lisa_runner import LisaRunner
from lisa.testsuite import TestResult
from lisa.util import LisaException, constants, hookimpl, plugin_manager
from lisa.util.parallel import (
    TaskManager,
    cancel,
    check_cancelled,
    set_global_task_manager,
)
from lisa.util.subclasses import Factory
from lisa.variable import VariableEntry, get_case_variables, replace_variables

ASR_RUNNER = "asr_540"


@dataclass_json()
@dataclass
class AsrTestCase(schema.TestCase):
    type: str = field(default=ASR_RUNNER)

    @classmethod
    def type_name(cls) -> str:
        return ASR_RUNNER


@contextmanager
def _cancel_on_sigint(defer: bool = False) -> Iterator[None]:
    if current_thread() is not main_thread():
        yield
        return
    previous = signal.getsignal(signal.SIGINT)
    if defer and getattr(previous, "_lisa_sigint_deferred", False):
        yield
        return
    interrupted = False
    # Nested teardown scopes must not reset the operator's interrupt count.
    interrupt_count: List[int] = getattr(previous, "_lisa_sigint_count", [0])

    def interrupt(signum: int, frame: Any) -> None:
        nonlocal interrupted
        interrupt_count[0] += 1
        cancel()
        if defer and interrupt_count[0] == 1:
            interrupted = True
            return
        if callable(previous):
            previous(signum, frame)
        # A synchronous scheduler cannot observe pending asyncio cancellation.
        raise KeyboardInterrupt()

    if previous == signal.SIG_IGN:
        yield
        return
    interrupt.__dict__["_lisa_sigint_count"] = interrupt_count
    interrupt.__dict__["_lisa_sigint_deferred"] = defer
    signal.signal(signal.SIGINT, interrupt)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)
    if interrupted:
        raise KeyboardInterrupt()


class AsrRootRunner(RootRunner):
    aggregate_notifier_errors = True

    async def start(self) -> None:
        await Action.start(self)
        with _cancel_on_sigint():
            self._start_with_cleanup()

    def _start_with_cleanup(self) -> None:
        self._results_collector: Optional[RunnerResult] = None
        failure: Optional[BaseException] = None
        try:
            transformer.run(
                self._runbook_builder, phase=constants.TRANSFORMER_PHASE_INIT
            )

            # update runbook for notifiers
            raw_data = copy.deepcopy(self._runbook_builder.raw_data)
            constants.RUNBOOK = replace_variables(
                raw_data, self._runbook_builder._variables
            )
            runbook = self._runbook_builder.resolve()
            self._runbook_builder.dump_variables()

            self._max_concurrency = runbook.concurrency
            self._log.debug(f"max concurrency is {self._max_concurrency}")

            self._results_collector = RunnerResult(schema.Notifier())
            register_notifier(self._results_collector)

            self._start_loop()
        except (Exception, KeyboardInterrupt) as e:
            failure = e
            self._log.exception("canceling runner due to exception", exc_info=e)
            cancel()
            raise
        finally:
            try:
                try:
                    self._cleanup()
                except (Exception, KeyboardInterrupt) as cleanup_error:
                    if failure is None:
                        raise
                    self._log.error(f"Additional teardown failure: {cleanup_error}")
            finally:
                if self._results_collector:
                    results: List[TestResultMessageBase] = [
                        x
                        for x in getattr(
                            self._results_collector, "results", {}
                        ).values()
                    ]
                    print_results(results, self._log.info)

        if self._results_collector:
            if any(x.status == TestStatus.QUEUED for x in results):
                # if there is any queued, it means there is some error in runner
                raise LisaException(
                    "Found queued test case, it's unexpected. See logs for details."
                )
            elif runbook.exit_with_failed_count:
                # pass failed count to exit code
                self.exit_code = sum(
                    1 for x in results if x.status == TestStatus.FAILED
                )
            else:
                self.exit_code = 0

    def _fetch_runners(self) -> Iterator[BaseRunner]:
        builder = self._runbook_builder
        runbook = builder.resolve(builder.variables)
        if runbook.transformer:
            raise LisaException("ASR lifecycle runs do not support transformers")
        if runbook.combinator:
            combinator = Factory[Combinator](Combinator).create_by_runbook(
                runbook.combinator
            )
            del builder.raw_data[constants.COMBINATOR]
            combinator.initialize()
            while True:
                variables = combinator.fetch(builder.variables)
                if variables is None:
                    break
                expanded = builder.derive(variables=variables)
                # Validate expansions before any unsupported transformer can run.
                yield from self._generate_runners(expanded, variables)
        else:
            yield from self._generate_runners(builder, builder.variables)

    def _generate_runners(
        self, runbook_builder: RunbookBuilder, variables: Dict[str, VariableEntry]
    ) -> Iterator[BaseRunner]:
        # group filters by runner type
        runbook = runbook_builder.resolve(variables=variables)
        if runbook.transformer:
            raise LisaException("ASR lifecycle runs do not support transformers")
        case_variables = get_case_variables(variables)
        runner_filters: Dict[str, List[schema.BaseTestCaseFilter]] = {}
        for raw_filter in runbook.testcase_raw:
            # by default run all filtered cases unless 'enable' is specified as false
            filter_ = schema.load_by_type(schema.BaseTestCaseFilter, raw_filter)
            if filter_.enabled:
                if filter_.type != ASR_RUNNER:
                    raise LisaException("ASR lifecycle runs cannot mix runner types")
                raw_filters: List[schema.BaseTestCaseFilter] = runner_filters.get(
                    filter_.type, []
                )
                if not raw_filters:
                    runner_filters[filter_.type] = raw_filters
                raw_filters.append(raw_filter)
            else:
                self._log.debug(f"Skip disabled filter: {raw_filter}.")

        # initialize runners
        factory = Factory[BaseRunner](BaseRunner)
        for runner_name, raw_filters in runner_filters.items():
            self._log.debug(
                f"create runner {runner_name} with {len(raw_filters)} filter(s)."
            )

            # keep filters to current runner's only.
            runbook.testcase = parse_testcase_filters(raw_filters)
            runner = factory.create_by_type_name(
                type_name=runner_name,
                runbook_builder=runbook_builder,
                runbook=runbook,
                index=self._runner_count,
                case_variables=case_variables,
                approved_root=True,
            )
            self._runners.append(runner)
            self._runner_count += 1
            runner.initialize()
            yield runner

    def _start_loop(self) -> None:
        # in case all of runners are disabled
        runner_iterator = self._fetch_runners()
        remaining_runners: List[BaseRunner] = []

        run_message = messages.TestRunMessage(
            status=messages.TestRunStatus.RUNNING,
        )
        notifier.notify(run_message)

        task_manager = TaskManager[None](self._max_concurrency, is_verbose=True)

        # set the global task manager for cancellation check
        set_global_task_manager(task_manager)
        has_more_runner = True

        # run until no idle workers are available and all runner are closed
        while task_manager.wait_worker() or has_more_runner or remaining_runners:
            assert task_manager.has_idle_worker()

            # submit tasks until idle workers are available
            while task_manager.has_idle_worker():
                for runner in remaining_runners[:]:
                    has_task = self._submit_runner_tasks(runner, task_manager)
                    if runner.is_done:
                        with _cancel_on_sigint(defer=True):
                            self._close_runner(runner)
                        remaining_runners.remove(runner)
                    if has_task:
                        # This makes the loop is deep first. It intends to
                        # complete the prior runners firstly, instead of start
                        # later runners.
                        continue

                if not self._idle_logged:
                    self._log.debug(
                        f"running count: {task_manager.running_count}, "
                        f"id: {[x.id for x in remaining_runners]} "
                    )

                if task_manager.has_idle_worker():
                    if has_more_runner:
                        # add new runner up to max concurrency if idle workers
                        # are available
                        try:
                            while len(remaining_runners) < self._max_concurrency:
                                runner = next(runner_iterator)
                                remaining_runners.append(runner)
                                self._log.debug(f"Added runner {runner.id}")
                        except StopIteration:
                            has_more_runner = False

                        self._idle_logged = False
                    else:
                        # reduce CPU utilization from infinite loop when idle
                        # workers are present but no task to run.
                        if not self._idle_logged:
                            self._log.debug(
                                "Idle worker available but no new runner..."
                            )
                            self._idle_logged = True
                        break

    def _close_runner(self, runner: BaseRunner) -> None:
        self._runners.remove(runner)
        try:
            runner.close()
        except Exception as e:
            self._log.warning(f"error on close runner {runner.id}: {e}")
            self.__dict__.setdefault("_close_errors", []).append(f"{runner.id}: {e}")

    def _cleanup(self) -> None:
        with _cancel_on_sigint(defer=True):
            for runner in self._runners[:]:
                self._close_runner(runner)
            errors = self.__dict__.pop("_close_errors", [])
            self._log.debug("waiting for all test result messages to be processed")
            try:
                flush_notifications()
            except Exception as e:
                self._log.warning(f"error on flush notifications: {e}")
                errors.append(f"notifications: {e}")
            try:
                transformer.run(
                    self._runbook_builder, constants.TRANSFORMER_PHASE_CLEANUP
                )
            except Exception as e:
                self._log.warning(f"error on run cleanup transformers: {e}")
                errors.append(f"cleanup transformers: {e}")
            if errors:
                raise LisaException("Runner teardown failed: " + "; ".join(errors))


class AsrLisaRunner(LisaRunner):
    test_result_type = AsrTestResult

    def __init__(
        self,
        runbook_builder: RunbookBuilder,
        runbook: schema.Runbook,
        index: int,
        case_variables: Dict[str, Any],
        *,
        approved_root: bool = False,
    ) -> None:
        super().__init__(runbook_builder, runbook, index, case_variables)
        self._approved_root = approved_root

    @classmethod
    def type_name(cls) -> str:
        return ASR_RUNNER

    def _load_platform(self) -> Platform:
        if not self._approved_root:
            raise LisaException("ASR runner requires the ASR lifecycle root")
        if str(self._case_variables.get("asr_540_enabled", "")).lower() != "true":
            raise LisaException("ASR requires case-visible asr_540_enabled=true")
        if (
            len(self._runbook.platform) != 1
            or self._runbook.platform[0].type != ASR_AZURE
        ):
            raise LisaException("ASR requires exactly one asr_azure platform")
        if not self.test_results or any(
            result.runtime_data.full_name != "Asr540.verify_asr_540"
            for result in self.test_results
        ):
            raise LisaException(
                "ASR requires a nonempty selection of only Asr540.verify_asr_540"
            )
        return AsrAzurePlatform(self._runbook.platform[0], approved_runner=True)

    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        try:
            super()._initialize(*args, **kwargs)
        except BaseException:
            if hasattr(self, "platform"):
                self.platform.runbook.keep_environment = (
                    constants.ENVIRONMENT_KEEP_ALWAYS
                )
            try:
                self.close()
            except Exception:
                self._log.exception("ASR runner initialization cleanup failed")
            raise

    def close(self) -> None:
        if getattr(self, "_asr_closed", False):
            return
        self._asr_closed = True
        with _cancel_on_sigint(defer=True):
            self._close_asr()

    def _close_asr(self) -> None:
        cancelled = False
        try:
            check_cancelled()
        except LisaException:
            cancelled = True
        environments = getattr(self, "environments", None) or []
        in_use = any(environment.is_in_use for environment in environments)
        if cancelled or in_use:
            self.platform.runbook.keep_environment = constants.ENVIRONMENT_KEEP_ALWAYS
        for environment in environments:
            if environment.is_in_use:
                self._log.warning("Retaining in-use environment and its logs")
                continue
            self._delete_environment_task(environment, [])
        if hasattr(self, "platform"):
            self.platform.cleanup()
        if not in_use:
            BaseRunner.close(self)

    def _run_task(
        self,
        task_method: Callable[..., None],
        environment: Environment,
        test_results: List[TestResult],
        **kwargs: Any,
    ) -> None:
        assert environment.is_in_use
        try:
            task_method(environment=environment, test_results=test_results, **kwargs)
            for test_result in test_results:
                # return assigned but not run cases
                if test_result.status == TestStatus.ASSIGNED:
                    test_result.set_status(TestStatus.QUEUED, "")
        finally:
            environment.is_in_use = False


class AsrRunHook:
    @hookimpl
    def get_root_runner(self, builder: RunbookBuilder) -> Optional[Type[RootRunner]]:
        raw_filters = builder.raw_data.get(constants.TESTCASE, []) or []
        runner_types = []
        for item in raw_filters:
            try:
                runner_types.append(
                    replace_variables(
                        item.get("type", constants.TESTCASE_TYPE_LISA),
                        builder.variables,
                    )
                )
            except LisaException:
                # Ordinary transformers may supply these variables later.
                continue
        if ASR_RUNNER not in runner_types:
            return None
        filters = builder.partial_resolve(constants.TESTCASE) or []
        active = [item for item in filters if item.get("enabled", True)]
        if any(item.get("type") == ASR_RUNNER for item in active):
            if any(item.get("type") != ASR_RUNNER for item in active):
                raise LisaException("ASR lifecycle runs cannot mix runner types")
            runbook = builder.resolve()
            if runbook.transformer:
                raise LisaException("ASR lifecycle runs do not support transformers")
            return AsrRootRunner
        return None


def register_asr_runner() -> None:
    if plugin_manager.get_plugin("asr_540_runner") is None:
        plugin_manager.register(AsrRunHook(), name="asr_540_runner")
