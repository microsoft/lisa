# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import copy
import os
import shutil
from functools import partial
from typing import Any, Callable, Dict, List, Optional, Set, cast

from lisa import (
    ResourceAwaitableException,
    SkippedException,
    development,
    notifier,
    schema,
    search_space,
    transformer,
)
from lisa.action import ActionStatus
from lisa.environment import (
    Environment,
    Environments,
    EnvironmentSpace,
    EnvironmentStatus,
    load_environments,
)
from lisa.messages import TestStatus
from lisa.platform_ import PlatformMessage, load_platform
from lisa.runner import BaseRunner
from lisa.testselector import select_testcases
from lisa.testsuite import TestCaseRequirement, TestResult, TestSuite
from lisa.util import (
    KernelPanicException,
    LisaException,
    NotMeetRequirementException,
    constants,
    deep_update_dict,
    is_unittest,
)
from lisa.util.os_resolver import infer_target_os
from lisa.util.parallel import Task, check_cancelled
from lisa.variable import VariableEntry


def _resolve_target_os(
    variables: Any,
) -> Optional[type]:
    """Return the target OS class if distro pre-filtering is enabled.

    The ``enable_distro_pre_filtering`` runbook variable (default ``false``)
    controls whether the pre-filter is active.  When set to ``true`` the
    function infers the target OS and filters test cases.  When missing or
    set to ``false`` the function returns ``None`` and all test cases are kept.
    """
    # Accept both raw dicts and VariableEntry-style mappings.
    if isinstance(variables, dict):
        raw = variables
    else:
        raw = {}
    # Check for the gate variable.  Treat missing / empty as "false".
    gate = raw.get("enable_distro_pre_filtering")
    if gate is None:
        return None
    # VariableEntry wraps the real value in .data; plain dicts don't.
    val = getattr(gate, "data", gate)
    if str(val).lower() not in ("true", "1", "yes"):
        return None
    return infer_target_os(variables)


def _resolve_target_platforms(runbook: schema.Runbook) -> List[str]:
    platform_runbook = runbook.platform[0]
    platform_types = [platform_runbook.type]
    if platform_runbook.guest_enabled:
        platform_types.extend(
            guest.type for guest in platform_runbook.guests if guest.type
        )
    return platform_types


def _resolve_target_capabilities(variables: Any) -> Optional[List[str]]:
    """Return the host capabilities the target provides, or ``None``.

    The ``enable_capability_pre_filtering`` runbook variable (default
    ``false``) gates the capability pre-filter. When enabled, the operator
    declares what the target host provides via ``target_host_capabilities``
    (comma-separated, e.g. ``mshv``). Cases requiring a capability not in
    that set are dropped at selection time.

    The return value distinguishes two states:

    * ``None`` — the gate is off (or the variable is missing). The
      pre-filter is skipped entirely and no case is dropped.
    * ``[]`` — the gate is on but the target declares no capabilities. The
      pre-filter is applied and every capability-gated case is dropped,
      because the target satisfies no capability requirement.
    """
    if isinstance(variables, dict):
        raw = variables
    else:
        raw = {}
    gate = raw.get("enable_capability_pre_filtering")
    if gate is None:
        return None
    gate_val = getattr(gate, "data", gate)
    if str(gate_val).lower() not in ("true", "1", "yes"):
        return None
    # The gate is on from here: always return a list, never ``None``, so an
    # explicitly empty declaration still applies the pre-filter.
    declared = raw.get("target_host_capabilities")
    if declared is None:
        return []
    declared_val = getattr(declared, "data", declared)
    if isinstance(declared_val, list):
        items = declared_val
    else:
        items = str(declared_val).split(",")
    return [item.strip() for item in items if str(item).strip()]


class LisaRunner(BaseRunner):
    @classmethod
    def type_name(cls) -> str:
        return constants.TESTCASE_TYPE_LISA

    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        super()._initialize(*args, **kwargs)

        # select test cases. When the target OS can be inferred from a
        # marketplace / gallery / vhd image variable, drop cases whose declared
        # supported_os/unsupported_os requirement makes them inapplicable to
        # that distro. This avoids the overhead of deploying an environment
        # just to mark cases as Skipped.
        # Use the full runbook variable pool (not ``self._case_variables``,
        # which only contains ``is_case_visible=True`` entries) so the
        # prefilter sees standard runbook variables like ``marketplace_image``
        # even when they are not marked case-visible.
        variables_pool = (
            getattr(self._runbook_builder, "variables", None) or self._case_variables
        )
        target_os = _resolve_target_os(variables_pool)
        target_platforms = _resolve_target_platforms(self._runbook)
        target_capabilities = _resolve_target_capabilities(variables_pool)
        selected_test_cases = select_testcases(
            filters=self._runbook.testcase,
            target_os=target_os,
            target_platforms=target_platforms,
            target_capabilities=target_capabilities,
        )

        # create test results
        self.test_results = [
            TestResult(f"{self.id}_{index}", runtime_data=case)
            for index, case in enumerate(selected_test_cases)
        ]
        # load predefined environments
        self.platform = load_platform(self._runbook.platform)
        self.platform.initialize()
        platform_message = PlatformMessage(name=self.platform.type_name())
        notifier.notify(platform_message)

        # load development settings
        development.load_development_settings(self._runbook.dev)

        # set flag to enable guest nodes.
        self._guest_enabled = self.platform.runbook.guest_enabled

        # load environments
        runbook_environments = load_environments(self._runbook.environment)
        if not runbook_environments:
            # if no runbook environment defined, generate from requirements
            self._merge_test_requirements(
                test_results=self.test_results,
                existing_environments=runbook_environments,
                platform_type=self.platform.type_name(),
            )
        self.environments: List[Environment] = [
            x for x in runbook_environments.values()
        ]
        self._log.debug(
            f"Candidate environment count: {len(self.environments)}. "
            f"Guest enabled: {self._guest_enabled}."
        )

    @property
    def is_done(self) -> bool:
        is_all_results_completed = all(
            result.is_completed for result in self.test_results
        )
        # all environment should not be used and not be deployed.
        is_all_environment_completed = hasattr(self, "environments") and all(
            (not env.is_in_use)
            and (env.status in [EnvironmentStatus.Prepared, EnvironmentStatus.Deleted])
            for env in self.environments
        )
        return is_all_results_completed and is_all_environment_completed

    def fetch_task(self) -> Optional[Task[None]]:
        self._prepare_environments()

        # Check for early stop conditions
        self._should_early_stop()

        self._cleanup_deleted_environments()
        self._cleanup_done_results()

        # sort environments by status
        available_environments = self._sort_environments(self.environments)
        available_results = self._sort_test_results(
            [x for x in self.test_results if x.can_run]
        )

        # check deletable environments
        delete_task = self._delete_unused_environments()
        if delete_task:
            return delete_task

        # Loop environments instead of test results, because it needs to reuse
        # environment as much as possible.
        if available_results and available_environments:
            # it means there are test cases and environment, so it needs to
            # schedule task.
            for environment in available_environments:
                if environment.is_in_use:
                    # skip in used environments
                    continue

                # Try to pick the designated test result from the current
                # priority. So it may not be able to get the designed test
                # result.
                environment_results = [
                    x
                    for x in available_results
                    if environment.source_test_result
                    and x.id_ == environment.source_test_result.id_
                ]
                if not environment_results:
                    if (
                        not environment.is_predefined
                    ) and environment.status == EnvironmentStatus.Prepared:
                        # If the environment is not deployed, it will be
                        # skipped until the source test result is found. It
                        # makes sure the deployment failure attaches to the
                        # source test result.
                        continue
                    environment_results = self._get_runnable_test_results(
                        test_results=available_results, environment=environment
                    )

                if not environment_results:
                    continue

                task = self._dispatch_test_result(
                    environment=environment, test_results=environment_results
                )
                # there is more checking conditions. If some conditions doesn't
                # meet, the task is None. If so, not return, and try next
                # conditions or skip this test case.
                if task:
                    return task

            if not any(
                x.is_in_use or x.status == EnvironmentStatus.New
                for x in available_environments
            ):
                # if there is no environment in used, new, and results are
                # not fit envs. those results cannot be run.
                self._skip_test_results(available_results)
        elif available_results:
            # no available environments, so mark all test results skipped.
            self._skip_test_results(available_results)
            self.status = ActionStatus.SUCCESS
        return None

    def close(self) -> None:
        cancelled = False
        try:
            check_cancelled()
        except LisaException:
            cancelled = True
        environments = getattr(self, "environments", None) or []
        in_use = any(environment.is_in_use for environment in environments)
        isolated = getattr(
            getattr(getattr(self, "platform", None), "_azure_runbook", None),
            "isolated_shared_resources",
            False,
        )
        if (cancelled or in_use) and isolated:
            self.platform.runbook.keep_environment = constants.ENVIRONMENT_KEEP_ALWAYS
        for environment in environments:
            if isolated and environment.is_in_use:
                self._log.warning("Retaining in-use environment and its logs")
                continue
            self._delete_environment_task(environment, [])
        if hasattr(self, "platform"):
            self.platform.cleanup()
        if not (isolated and in_use):
            super().close()

    def _dispatch_test_result(
        self, environment: Environment, test_results: List[TestResult]
    ) -> Optional[Task[None]]:
        check_cancelled()

        assert test_results
        can_run_results = test_results
        # deploy
        if environment.status == EnvironmentStatus.Prepared and can_run_results:
            return self._generate_task(
                task_method=self._deploy_environment_task,
                environment=environment,
                test_results=can_run_results[:1],
            )

        # run on deployed environment
        can_run_results = [x for x in can_run_results if x.can_run]
        if environment.status == EnvironmentStatus.Deployed and can_run_results:
            if self._guest_enabled:
                return self._generate_task(
                    task_method=self._initialize_environment_task,
                    environment=environment,
                    test_results=can_run_results[:1],
                )

            selected_test_results = self._get_test_result_to_run(
                test_results=test_results, environment=environment
            )
            if selected_test_results:
                return self._generate_task(
                    task_method=self._run_test_task,
                    environment=environment,
                    test_results=selected_test_results,
                    case_variables=self._case_variables,
                )

            # Check if there is case to run in a connected environment. If so,
            # initialize the environment
            initialization_results = self._get_runnable_test_results(
                test_results=test_results,
                environment_status=EnvironmentStatus.Connected,
                environment=environment,
            )
            if initialization_results:
                return self._generate_task(
                    task_method=self._initialize_environment_task,
                    environment=environment,
                    test_results=initialization_results,
                )

        # run on connected environment
        can_run_results = [x for x in can_run_results if x.can_run]
        if environment.status == EnvironmentStatus.Connected and can_run_results:
            selected_test_results = self._get_test_result_to_run(
                test_results=test_results, environment=environment
            )
            if selected_test_results:
                return self._generate_task(
                    task_method=self._run_test_task,
                    environment=environment,
                    test_results=selected_test_results,
                    case_variables=self._case_variables,
                )

        return None

    def _delete_unused_environments(self) -> Optional[Task[None]]:
        available_environments = self._sort_environments(self.environments)
        # check deletable environments
        for environment in available_environments:
            # if an environment is in using, or not deployed, they won't be
            # deleted until end of runner.
            if environment.is_in_use or environment.status in [
                EnvironmentStatus.New,
                EnvironmentStatus.Prepared,
            ]:
                continue

            can_run_results = self._get_runnable_test_results(
                self.test_results, environment=environment
            )
            if not can_run_results:
                # no more test need this environment, delete it.
                self._log.debug(
                    f"generating delete environment task on '{environment.name}'"
                )
                return self._generate_task(
                    task_method=self._delete_environment_task,
                    environment=environment,
                    test_results=[],
                )
        return None

    def _prepare_environments(self) -> None:
        if all(x.status != EnvironmentStatus.New for x in self.environments):
            return

        proceeded_environments: List[Environment] = []
        for candidate_environment in self.environments:
            success = True
            if candidate_environment.status == EnvironmentStatus.New:
                success = self._prepare_environment(candidate_environment)
            if success:
                proceeded_environments.append(candidate_environment)

        # sort by environment source and cost cases
        # user defined should be higher priority than test cases' requirement
        proceeded_environments.sort(key=lambda x: (not x.is_predefined, x.cost))

        self.environments = proceeded_environments

    def _deploy_environment_task(
        self, environment: Environment, test_results: List[TestResult]
    ) -> None:
        test_result: Optional[TestResult] = None
        try:
            test_result = test_results[0]
            requirement = test_result.runtime_data.metadata.requirement
            if not requirement.remote_connection_required:
                environment.source_test_result = test_result
            test_result.subscribe_log(environment.log)
            try:
                # Attempt to deploy the environment
                self.platform.deploy_environment(environment)
                assert (
                    environment.status == EnvironmentStatus.Deployed
                ), f"actual: {environment.status}"
                self._reset_awaitable_timer("deploy")
            except ResourceAwaitableException as e:
                if self._is_awaitable_timeout("deploy"):
                    self._log.info(
                        f"[{environment.name}] timeout on waiting for more resource: "
                        f"{e}, skip assigning case."
                    )
                    raise SkippedException(e)
                else:
                    # rerun prepare to calculate resource again.
                    self._delete_environment_task(
                        environment=environment, test_results=[]
                    )
                    environment.status = EnvironmentStatus.New
        except Exception as e:
            if self._need_retry(environment):
                # if need retry, the environment should be deleted before setting the
                # status to new, otherwise, the environment won't be cleaned up.
                self._delete_environment_task(environment=environment, test_results=[])
                environment.status = EnvironmentStatus.New
            else:
                # Final attempt failed; handle the failure
                if test_result:
                    self._attach_failed_environment_to_result(
                        environment=environment,
                        result=test_result,
                        exception=e,
                    )
                self._delete_environment_task(environment=environment, test_results=[])
                if not test_result:
                    raise
        finally:
            if test_result:
                test_result.unsubscribe_log(environment.log)

    def _initialize_environment_task(
        self, environment: Environment, test_results: List[TestResult]
    ) -> None:
        self._log.debug(f"start initializing task on '{environment.name}'")
        assert test_results
        try:
            environment.initialize()
            assert (
                environment.status == EnvironmentStatus.Connected
            ), f"actual: {environment.status}"
            transformer.run(
                self._runbook_builder,
                phase=constants.TRANSFORMER_PHASE_ENVIRONMENT_CONNECTED,
                environment=environment,
            )
            if self._guest_enabled:
                guest_environment = environment.get_guest_environment()
                guest_environment.nodes.initialize()
        except Exception as e:
            self._attach_failed_environment_to_result(
                environment=environment,
                result=test_results[0],
                exception=e,
            )
            self._delete_environment_task(environment=environment, test_results=[])

    def _run_test_task(
        self,
        environment: Environment,
        test_results: List[TestResult],
        case_variables: Dict[str, VariableEntry],
    ) -> None:
        self._log.debug(
            f"start running cases on '{environment.name}', "
            f"status {environment.status.name}, "
            f"guest enabled: {self._guest_enabled}"
        )
        assert test_results
        assert len(test_results) == 1, (
            f"single test result to run, " f"but {len(test_results)} found."
        )
        test_result = test_results[0]
        suite_metadata = test_result.runtime_data.metadata.suite
        test_suite: TestSuite = suite_metadata.test_class(
            suite_metadata,
        )
        # Deployed-only suites may opt into reuse if they restore guest state.
        # Other deployed tests retain their existing teardown behavior because
        # connecting inside a case bypasses the connected-phase transformers.
        if (
            environment.status == EnvironmentStatus.Deployed
            and not suite_metadata.reuse_deployed_environment
        ):
            environment.mark_dirty()

        tested_environment = environment
        if self._guest_enabled:
            tested_environment = environment.get_guest_environment()
            # Guest environments are transient wrappers, so mark the scheduled
            # parent as used as well.
            environment.is_new = False

        was_connected = tested_environment.status == EnvironmentStatus.Connected
        test_suite.start(
            environment=tested_environment,
            case_results=test_results,
            case_variables=case_variables,
        )
        if not was_connected and (
            tested_environment.status == EnvironmentStatus.Connected
            or any(node._is_initialized for node in tested_environment.nodes.list())
        ):
            environment.mark_dirty()
        # release environment reference to optimize memory.
        test_result.environment = None

        # Some test cases may break the ssh connections. To reduce side effects
        # on next test cases, close the connection after each test run. It will
        # be connected on the next command automatically.
        tested_environment.nodes.close()
        # Try to connect node(s), if cannot access node(s) of this environment,
        # set the current environment as Bad. So that this environment won't be reused.
        # Cases that explicitly opt out of remote connections use control-plane
        # operations instead. Preserve the existing check for the default True.
        if (
            was_connected
            and not is_unittest()
            and test_result.runtime_data.metadata.requirement.remote_connection_required
            and not tested_environment.nodes.test_connections()
        ):
            environment.status = EnvironmentStatus.Bad
            self._log.debug(
                f"set environment '{environment.name}' as bad, "
                f"because after test case '{test_result.name}', "
                f"node(s) cannot be accessible."
            )
            try:
                # check panic when node(s) in bad status
                environment.nodes.check_kernel_panics()
            except KernelPanicException as e:
                # not throw exception here, since it will cancel all tasks
                # just print log here and set test result status as failed
                test_result.set_status(TestStatus.FAILED, str(e))
                self._log.debug(
                    "found kernel panic from the node(s) of "
                    f"'{environment.name}': {e}"
                )
        tested_environment.nodes.close()

        # keep failed environment, not to delete
        if (
            test_result.status == TestStatus.FAILED
            and self.platform.runbook.keep_environment
            == constants.ENVIRONMENT_KEEP_FAILED
        ):
            self._log.debug(
                f"keep environment '{environment.name}', "
                f"because keep_environment is 'failed', "
                f"and test case '{test_result.name}' failed on it."
            )
            environment.status = EnvironmentStatus.Deleted

        # if an environment is in bad status, it will be deleted, not run more
        # test cases. But if the setting is to keep failed environment, it may
        # be kept in above logic.
        if environment.status == EnvironmentStatus.Bad or environment.is_dirty:
            self._log.debug(
                f"delete environment '{environment.name}', "
                f"because it's in Bad status or marked as dirty."
            )
            self._delete_environment_task(
                environment=environment, test_results=test_results
            )

        # Rerun test case, if the test case is not passed (failed or attempted),
        # and set to retry.
        if (
            test_result.status not in [TestStatus.PASSED, TestStatus.SKIPPED]
            and test_result.retried_times < test_result.runtime_data.retry
        ):
            self._log.debug(
                f"retry test case '{test_result.name}' on "
                f"environment '{environment.name}'"
            )
            self._delete_environment_task(
                environment=environment, test_results=test_results
            )
            environment.status = EnvironmentStatus.New

            test_result.retried_times += 1
            test_result.set_status(TestStatus.QUEUED, "")
            # clean up error message by set it to empty explicitly. The
            # set_status doesn't clean it, since it appends.
            test_result.message = ""
            test_result.environment = environment

    def _delete_environment_task(
        self, environment: Environment, test_results: List[TestResult]
    ) -> None:
        """
        May be called async
        """
        # the predefined environment shouldn't be deleted, because it
        # serves all test cases.
        if environment.status == EnvironmentStatus.Deleted or (
            environment.status == EnvironmentStatus.Prepared
            and not environment.is_in_use
        ):
            # The prepared only environment doesn't need to be deleted.
            # It may cause platform fail to delete non-existing environment.
            environment.status = EnvironmentStatus.Deleted
        else:
            try:
                self.platform.delete_environment(environment)
            except Exception as e:
                self._log.debug(
                    f"error on deleting environment '{environment.name}': {e}"
                )

    def _prepare_environment(self, environment: Environment) -> bool:
        success = True
        try:
            try:
                self.platform.prepare_environment(environment)
                self._reset_awaitable_timer("prepare")
            except ResourceAwaitableException as e:
                # if timed out, raise the exception and skip the test case. If
                # not, do nothing to keep env as new to try next time.
                if self._is_awaitable_timeout("prepare"):
                    raise SkippedException(e)
        except Exception as e:
            success = False

            matched_result = self._match_failed_environment_with_result(
                environment=environment,
                candidate_results=self.test_results,
                exception=e,
            )
            self._attach_failed_environment_to_result(
                environment=environment,
                result=matched_result,
                exception=e,
            )

        return success

    def _cleanup_deleted_environments(self) -> None:
        # remove reference to unused environments. It can save memory on big runs.
        new_environments: List[Environment] = []
        for environment in self.environments[:]:
            if environment.status != EnvironmentStatus.Deleted:
                new_environments.append(environment)
        self.environments = new_environments

    def _cleanup_done_results(self) -> None:
        # remove reference to completed test results. It can save memory on big runs.
        remaining_results: List[TestResult] = []
        for test_result in self.test_results[:]:
            if not test_result.is_completed:
                remaining_results.append(test_result)
        self.test_results = remaining_results

    def _generate_task(
        self,
        task_method: Callable[..., None],
        environment: Environment,
        test_results: List[TestResult],
        **kwargs: Any,
    ) -> Task[None]:
        assert not environment.is_in_use
        environment.is_in_use = True
        for test_result in test_results:
            # return assigned but not run cases
            if test_result.status == TestStatus.QUEUED:
                test_result.set_status(TestStatus.ASSIGNED, "")

        task = partial(
            self._run_task,
            task_method,
            environment=environment,
            test_results=test_results,
            **kwargs,
        )
        return Task(self.generate_task_id(), task, self._log)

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

    def _match_failed_environment_with_result(
        self,
        environment: Environment,
        candidate_results: List[TestResult],
        exception: Exception,
    ) -> TestResult:
        if environment.source_test_result and environment.source_test_result.is_queued:
            matched_results = [environment.source_test_result]
        else:
            matched_results = self._get_runnable_test_results(
                test_results=candidate_results,
                environment=environment,
            )
        if not matched_results:
            self._log.info(
                "No requirement of test case is suitable for the preparation "
                f"error of the environment '{environment.name}'. "
                "Randomly attach a test case to this environment. "
                "This may be because the platform failed before populating the "
                "features into this environment.",
            )
            matched_results = [
                result for result in self.test_results if result.is_queued
            ]
        if not matched_results:
            raise LisaException(
                "There are no remaining test results to run, so preparation "
                "errors cannot be appended to the test results. Please correct "
                "the error and run again. "
                f"original exception: {exception}"
            )

        return matched_results[0]

    def _attach_failed_environment_to_result(
        self,
        environment: Environment,
        result: TestResult,
        exception: Exception,
    ) -> None:
        # make first fit test case failed by deployment,
        # so deployment failure can be tracked.
        environment.platform = self.platform
        result.environment = environment
        self._copy_env_log(environment, result)
        result.handle_exception(
            exception=exception, log=environment.log, phase="deployment"
        )
        self._log.info(
            f"'{environment.name}' attached to test case "
            f"'{result.runtime_data.metadata.full_name}({result.id_})': "
            f"{exception}"
        )
        # release environment reference to optimize memory.
        result.environment = None

    def _get_runnable_test_results(
        self,
        test_results: List[TestResult],
        use_new_environment: Optional[bool] = None,
        environment_status: Optional[EnvironmentStatus] = None,
        environment: Optional[Environment] = None,
    ) -> List[TestResult]:
        results = [
            x
            for x in test_results
            if x.is_queued
            and (
                use_new_environment is None
                or x.runtime_data.use_new_environment == use_new_environment
            )
            and (
                environment_status is None
                or self._matches_environment_status(
                    x.runtime_data.metadata.requirement.environment_status,
                    environment_status,
                )
            )
        ]
        if environment:
            runnable_results: List[TestResult] = []
            for result in results:
                # use guest environment to check
                tested_environment = environment
                if self._guest_enabled:
                    tested_environment = environment.get_guest_environment()
                try:
                    if result.check_environment(
                        environment=tested_environment,
                        environment_platform_type=self._get_test_platform_type(
                            result, self.platform.type_name()
                        ),
                        save_reason=True,
                    ) and (
                        not result.runtime_data.use_new_environment
                        or environment.is_new
                    ):
                        runnable_results.append(result)
                except SkippedException as e:
                    if not result.environment:
                        result.environment = environment
                    # when check the environment, the test result may be marked
                    # as skipped, due to the test result is assumed not to match
                    # any environment.
                    result.handle_exception(e, log=self._log, phase="check")
            results = runnable_results

        # only select one test case, which needs the new environment. Others
        # will be dropped to next environment.
        if sum(1 for x in results if x.runtime_data.use_new_environment) > 1:
            new_results: List[TestResult] = []
            has_new_result: bool = False
            for x in results:
                if x.runtime_data.use_new_environment:
                    # skip from second new result
                    if has_new_result:
                        continue
                    has_new_result = True
                    new_results.append(x)
                else:
                    new_results.append(x)
            results = new_results

        results = self._sort_test_results(results)
        return results

    def _matches_environment_status(
        self,
        requirement_status: EnvironmentStatus,
        actual_status: EnvironmentStatus,
    ) -> bool:
        if requirement_status == actual_status:
            return True

        if (
            self._guest_enabled
            and actual_status == EnvironmentStatus.Connected
            and requirement_status == EnvironmentStatus.Deployed
        ):
            return True

        return False

    def _get_test_result_to_run(
        self, test_results: List[TestResult], environment: Environment
    ) -> List[TestResult]:
        to_run_results = self._get_runnable_test_results(
            test_results=test_results,
            environment_status=environment.status,
            environment=environment,
        )
        if to_run_results:
            to_run_test_result = next(
                (x for x in to_run_results if x.runtime_data.use_new_environment),
                None,
            )
            if not to_run_test_result:
                to_run_test_result = to_run_results[0]
            to_run_results = [to_run_test_result]

        return to_run_results

    def _sort_environments(self, environments: List[Environment]) -> List[Environment]:
        results: List[Environment] = []
        # sort environments by the status list
        sorted_status = [
            EnvironmentStatus.Connected,
            EnvironmentStatus.Deployed,
            EnvironmentStatus.Prepared,
            EnvironmentStatus.New,
        ]
        if environments:
            for status in sorted_status:
                results.extend(
                    x for x in environments if x.status == status and x.is_alive
                )
        return results

    def _sort_test_results(self, test_results: List[TestResult]) -> List[TestResult]:
        results = test_results.copy()
        # sort by priority, use new environment, environment status and suite name.
        results.sort(
            key=lambda r: str(r.runtime_data.metadata.suite.name),
        )
        # this step make sure Deployed is before Connected
        results.sort(
            reverse=True,
            key=lambda r: str(r.runtime_data.metadata.requirement.environment_status),
        )
        results.sort(
            reverse=True,
            key=lambda r: str(r.runtime_data.use_new_environment),
        )
        results.sort(key=lambda r: r.runtime_data.metadata.priority)
        return results

    def _skip_test_results(
        self,
        test_results: List[TestResult],
        additional_reason: str = "no available environment",
    ) -> None:
        for test_result in test_results:
            if test_result.is_completed:
                # already completed, don't skip it.
                continue

            if test_result.check_results and test_result.check_results.reasons:
                reasons = f"{additional_reason}: " + "; ".join(
                    test_result.check_results.reasons
                )
            else:
                reasons = additional_reason

            test_result.set_status(TestStatus.SKIPPED, reasons)

    def _get_ignored_features(self, nodes: List[schema.NodeSpace]) -> Set[str]:
        ignored_features: Set[str] = set()
        if hasattr(self, "platform") and self.platform.runbook.ignored_capability:
            ignored_capability = set(
                map(str.lower, self.platform.runbook.ignored_capability)
            )
            for node_requirement in nodes:
                for feature_set in [
                    node_requirement.features,
                    node_requirement.excluded_features,
                ]:
                    if feature_set:
                        for feature in list(feature_set):
                            if str(feature).lower() in ignored_capability:
                                feature_set.remove(feature)
                                ignored_features.add(str(feature))
        return ignored_features

    def _merge_test_requirements(
        self,
        test_results: List[TestResult],
        existing_environments: Environments,
        platform_type: str,
    ) -> None:
        assert platform_type

        cases_ignored_features: Dict[str, Set[str]] = {}
        # if platform defined requirement, replace the requirement from
        # test case.
        for test_result in test_results:
            # the platform requirement maybe used later, so it won't be a shared
            # object cross test results.
            platform_requirement = self._create_platform_requirement()
            test_req: TestCaseRequirement = test_result.runtime_data.requirement
            environment_requirement: Optional[EnvironmentSpace] = None

            check_result = test_result.check_platform(
                self._get_test_platform_type(test_result, platform_type)
            )
            if not check_result.result:
                test_result.set_status(TestStatus.SKIPPED, check_result.reasons)
                continue

            if test_result.can_run:
                assert test_req.environment

                ignored_features = self._get_ignored_features(
                    test_req.environment.nodes
                )
                if ignored_features:
                    cases_ignored_features[test_result.name] = ignored_features

                if getattr(self, "_guest_enabled", False):
                    environment_requirement = self._create_guest_parent_requirement(
                        platform_requirement
                    )
                else:
                    environment_requirement = copy.deepcopy(test_req.environment)

                if platform_requirement and not getattr(self, "_guest_enabled", False):
                    self._merge_platform_requirement(
                        environment_requirement,
                        platform_requirement,
                        test_result,
                    )

            if test_result.can_run:
                # the requirement may be skipped by high platform requirement.
                assert environment_requirement
                env = existing_environments.from_requirement(environment_requirement)
                if env:
                    # if env prepare or deploy failed and the test result is not
                    # run, the failure will attach to this test result.
                    env.source_test_result = test_result
                    self._log.debug(
                        f"created environment '{env.name}' for {test_result.id_}"
                    )

        for case_name, ignored_features in cases_ignored_features.items():
            self._log.debug(
                f"the feature(s) {ignored_features} have "
                f"been ignored for case {case_name}"
            )

    def _create_guest_parent_requirement(
        self, platform_requirement: Optional[schema.NodeSpace]
    ) -> EnvironmentSpace:
        if platform_requirement:
            return EnvironmentSpace(nodes=[platform_requirement])

        return EnvironmentSpace(nodes=[schema.NodeSpace()])

    def _get_test_platform_type(
        self, test_result: TestResult, platform_type: str
    ) -> str:
        if not getattr(self, "_guest_enabled", False):
            return platform_type

        requirement = test_result.runtime_data.requirement
        if (
            not requirement
            or not requirement.platform_type
            or len(requirement.platform_type.items) == 0
        ):
            return platform_type

        platform_runbook = cast(schema.Platform, self.platform.runbook)
        for guest_runbook in platform_runbook.guests:
            guest_platform_type = getattr(guest_runbook, "type", "")
            if (
                guest_platform_type
                and test_result.check_platform(guest_platform_type).result
            ):
                return guest_platform_type

        return platform_type

    def _merge_platform_requirement(
        self,
        environment_requirement: EnvironmentSpace,
        platform_requirement: schema.NodeSpace,
        test_result: TestResult,
    ) -> None:
        node_count = 1

        if platform_requirement.node_count:
            # get minimum node count from the runbook.
            node_count = search_space.choose_value_countspace(
                platform_requirement.node_count,
                platform_requirement.node_count,
            )

            # Reset to 1 since platform_requirement will be used as
            # a template for intersecting with individual node
            # requirements, not for the entire environment
            platform_requirement.node_count = 1

        # Use the larger node count between test requirements and
        # runbook settings to support scaling scenarios where
        # runbook overrides test defaults
        node_count = max(len(environment_requirement.nodes), node_count)
        node_requirement_data: Dict[str, Any] = {}
        for index in range(node_count):
            if index < len(environment_requirement.nodes):
                node_requirement = environment_requirement.nodes[index]

                node_requirement_data = node_requirement.to_dict()  # type: ignore
            else:
                # Runbook has bigger node count, copy from the last
                # node space of the environment.
                node_requirement = schema.load_by_type(
                    schema.NodeSpace, node_requirement_data
                )

            assert node_requirement_data, "Node requirement data is missing"
            original_node_requirement = schema.load_by_type(
                schema.NodeSpace, node_requirement_data
            )
            node_platform_requirement = copy.deepcopy(platform_requirement)

            # Manage the union of the platform requirements and the node
            # requirements before taking the intersection of
            # the rest of the requirements.
            node_platform_requirement.features = search_space.SetSpace(
                True,
                (
                    node_platform_requirement.features.items
                    if node_platform_requirement.features
                    else []
                )
                + (
                    original_node_requirement.features.items
                    if original_node_requirement.features
                    else []
                ),
            )
            node_platform_requirement.excluded_features = search_space.SetSpace(
                False,
                (
                    node_platform_requirement.excluded_features.items
                    if node_platform_requirement.excluded_features
                    else []
                )
                + (
                    original_node_requirement.excluded_features.items
                    if original_node_requirement.excluded_features
                    else []
                ),
            )

            try:
                node_requirement = original_node_requirement.intersect(
                    node_platform_requirement
                )
            except NotMeetRequirementException as e:
                test_result.set_status(TestStatus.SKIPPED, str(e))
                break

            platform_extended_schemas_object = getattr(
                node_platform_requirement, "extended_schemas", None
            )
            node_extended_schemas_object = getattr(
                node_requirement, "extended_schemas", None
            )
            assert isinstance(platform_extended_schemas_object, dict)
            assert isinstance(node_extended_schemas_object, dict)
            platform_extended_schemas = cast(
                Dict[str, Any], platform_extended_schemas_object
            )
            node_extended_schemas = cast(Dict[str, Any], node_extended_schemas_object)
            node_requirement.extended_schemas = deep_update_dict(
                platform_extended_schemas,
                node_extended_schemas,
            )
            if index < len(environment_requirement.nodes):
                environment_requirement.nodes[index] = node_requirement
            else:
                # add extra nodes, which is more from runbook.
                environment_requirement.nodes.append(node_requirement)

    def _create_platform_requirement(self) -> Optional[schema.NodeSpace]:
        if not hasattr(self, "platform"):
            return None

        platform_requirement_data = cast(
            schema.Platform, self.platform.runbook
        ).requirement
        if platform_requirement_data is None:
            return None

        platform_requirement: schema.NodeSpace = schema.load_by_type(
            schema.NodeSpace, platform_requirement_data
        )
        # fill in required fields as max capability. So it can be
        # used as a capability in next steps to merge with test requirement.
        if not platform_requirement.disk:
            platform_requirement.disk = schema.DiskOptionSettings()
        if not platform_requirement.network_interface:
            platform_requirement.network_interface = (
                schema.NetworkInterfaceOptionSettings()
            )

        return platform_requirement

    def _copy_env_log(self, environment: Environment, test_result: TestResult) -> None:
        # Skip this function for Unit test since it does not have environment log dir.
        # The value of environment_log_path is ".", so this code would attempt to copy
        # entire lisa code to the test log folder for unittest.
        if is_unittest():
            return
        if not environment.source_test_result:
            self._log.debug(
                "No source test result found for environment log copy, "
                "maybe it's failed when preparing the environment."
            )
            return
        environment_log_path = environment.log_path
        destination_path = os.path.join(
            test_result.get_case_log_path(), os.path.basename(environment_log_path)
        )

        try:
            shutil.copytree(environment_log_path, destination_path, dirs_exist_ok=True)
        except Exception as e:
            self._log.debug(f"Failed to copy environment log to case log: {e}")

    def _should_early_stop(self) -> bool:
        """
        Determines if test execution should be stopped early due to a failure,
        based on the runbook configuration. If so, marks all unstarted tests as skipped.
        Returns True if early stop is triggered, otherwise False.
        """
        early_stop_triggered = False
        early_stop_reason = ""
        # Check if the runbook requests to exit on the first failure
        if self._runbook.exit_on_first_failure:
            any_failed = any(
                test_result.status == TestStatus.FAILED
                for test_result in self.test_results
            )
            if any_failed:
                self._log.info("Early termination: at least one test case failed.")
                early_stop_triggered = True
                early_stop_reason = "at least one test case failed."

        if early_stop_triggered:
            # Mark all not-yet-started test cases as skipped due to early stop
            for test_result in self.test_results:
                if test_result.can_run:
                    test_result.set_status(
                        TestStatus.SKIPPED,
                        "Test execution stopped early because the condition was met: "
                        f"{early_stop_reason}",
                    )

        return early_stop_triggered
