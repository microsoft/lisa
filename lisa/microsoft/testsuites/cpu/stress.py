# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
from __future__ import annotations

from lisa import (
    Logger,
    Node,
    TestCaseMetadata,
    TestSuite,
    TestSuiteMetadata,
    simple_requirement,
)
from lisa.microsoft.testsuites.cpu.common import verify_cpu_hot_plug

# 10 offline-online passes over every idle cpu. On a 372 vCPU size the passes
# took about 50 minutes, close to the default case timeout of 1 hour.
STRESS_CPU_HOT_PLUG_RUN_TIMES = 10
STRESS_CPU_HOT_PLUG_TIMEOUT = 3600 * 2


@TestSuiteMetadata(
    area="cpu",
    category="stress",
    description="""
    This test suite is used to run cpu related tests under stress.
    """,
)
class CPUStressSuite(TestSuite):
    @TestCaseMetadata(
        description="""
            This test will check cpu hotplug under stress.
            Detailed steps please refer case verify_cpu_hot_plug.
            """,
        priority=3,
        timeout=STRESS_CPU_HOT_PLUG_TIMEOUT,
        requirement=simple_requirement(
            min_core_count=32,
        ),
    )
    def stress_cpu_hot_plug(self, log: Logger, node: Node) -> None:
        verify_cpu_hot_plug(log, node, STRESS_CPU_HOT_PLUG_RUN_TIMES)
