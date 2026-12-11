# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
from __future__ import annotations

from microsoft.testsuites.cpu.common import verify_cpu_hot_plug

from lisa import (
    Logger,
    Node,
    TestCaseMetadata,
    TestSuite,
    TestSuiteMetadata,
    simple_requirement,
)

# 10 offline-online passes over every idle cpu. A pass costs about 2 to 2.5
# seconds per cpu, so 10 passes over the ~370 idle cpus of the largest sizes
# take 2 to 2.5 hours, beyond the default case timeout of 1 hour.
STRESS_CPU_HOT_PLUG_RUN_TIMES = 10
STRESS_CPU_HOT_PLUG_TIMEOUT = 3600 * 3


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
