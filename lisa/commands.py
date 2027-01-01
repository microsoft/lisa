# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import asyncio
import functools
import sys
from argparse import Namespace
from typing import Iterable, Optional, Type, cast

from lisa import messages, notifier, schema
from lisa.parameter_parser.runbook import RunbookBuilder
from lisa.runner import RootRunner
from lisa.runners.lisa_runner import _resolve_target_capabilities
from lisa.testselector import select_testcases
from lisa.testsuite import TestCaseRuntimeData
from lisa.util import LisaException, constants, hookspec, plugin_manager
from lisa.util.logger import enable_console_timestamp, get_logger
from lisa.util.os_resolver import infer_target_os
from lisa.util.perf_timer import create_timer

_get_init_logger = functools.partial(get_logger, "init")


def run(args: Namespace) -> int:
    enable_console_timestamp()
    builder = RunbookBuilder.from_path(args.runbook, args.variables)
    runner_type = plugin_manager.hook.get_root_runner(builder=builder) or RootRunner

    notifier_data = builder.partial_resolve(constants.NOTIFIER)
    if notifier_data:
        notifier_runbook = schema.load_by_type_many(schema.Notifier, notifier_data)
        notifier.initialize(
            runbooks=notifier_runbook,
            aggregate_errors=getattr(runner_type, "aggregate_notifier_errors", False),
        )
    run_message = messages.TestRunMessage(
        runbook_name=builder.partial_resolve(constants.NAME),
        test_project=builder.partial_resolve(constants.TEST_PROJECT),
        test_pass=builder.partial_resolve(constants.TEST_PASS),
        run_name=constants.RUN_NAME,
        tags=builder.partial_resolve(constants.TAGS),
    )
    notifier.notify(run_message)

    run_status = messages.TestRunStatus.FAILED
    run_timer = create_timer()
    run_error_message = ""
    try:
        runner = runner_type(runbook_builder=builder)
        asyncio.run(runner.start())
        run_status = messages.TestRunStatus.SUCCESS
    except Exception as e:
        run_error_message = str(e)
        raise
    finally:
        run_failed = sys.exc_info()[0] is not None
        try:
            run_message.status = run_status
            run_message.elapsed = run_timer.elapsed()
            run_message.message = run_error_message
            notifier.notify(run_message)
            notifier.finalize()
        except Exception:
            if not run_failed:
                raise
            _get_init_logger("notifier").exception(
                "Notifier finalization failed; preserving the original run error"
            )
        finally:
            run_finalize()

    return runner.exit_code


def run_finalize() -> None:
    try:
        plugin_manager.hook.on_run_finalize()
    except Exception as exception:
        log = _get_init_logger("run_finalize")
        log.info(f"run_finalize failed with error {exception}")


# check runbook
def check(args: Namespace) -> int:
    RunbookBuilder.from_path(args.runbook, args.variables)
    return 0


def list_start(args: Namespace) -> int:
    builder = RunbookBuilder.from_path(args.runbook, args.variables)
    list_all = cast(Optional[bool], args.list_all)
    log = _get_init_logger("list")
    if args.type == constants.LIST_CASE:
        # Resolve target OS from runbook variables so the listing reflects
        # the same distro pre-filter the runner will apply.
        case_variables = {name: entry.data for name, entry in builder.variables.items()}
        gate = case_variables.get("enable_distro_pre_filtering")
        if gate is not None and str(gate).lower() in ("true", "1", "yes"):
            target_os = infer_target_os(case_variables)
        else:
            target_os = None
        target_capabilities = _resolve_target_capabilities(case_variables)
        if list_all:
            cases: Iterable[TestCaseRuntimeData] = select_testcases(
                target_os=target_os,
                target_capabilities=target_capabilities,
                apply_stable_gate=False,
            )
        else:
            criteria_dict = builder.partial_resolve(constants.TESTCASE)
            criteria = schema.load_by_type_many(schema.TestCase, criteria_dict)
            cases = select_testcases(
                criteria,
                target_os=target_os,
                target_capabilities=target_capabilities,
            )
        for case_data in cases:
            log.info(
                f"case: {case_data.name}, suite: {case_data.metadata.suite.name}, "
                f"area: {case_data.suite.area}, "
                f"category: {case_data.suite.category}, "
                f"tags: {','.join(case_data.suite.tags)}, "
                f"priority: {case_data.priority}"
            )
    else:
        raise LisaException(f"unknown list type '{args.type}'")
    log.info("list information here")
    return 0


class CommandHookSpec:
    @hookspec(firstresult=True)  # type: ignore[misc]
    def get_root_runner(self, builder: RunbookBuilder) -> Optional[Type[RootRunner]]:
        """Optionally provide a root runner for an extension's runbook."""
        ...

    @hookspec
    def on_run_finalize(self) -> None:
        """
        Take action when run runner is being finalized
        """
        ...


plugin_manager.add_hookspecs(CommandHookSpec)
