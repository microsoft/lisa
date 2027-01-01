# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import xml.etree.ElementTree as ET  # noqa: N817
from argparse import Namespace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import List, Type
from unittest import TestCase
from unittest.mock import Mock, patch

from assertpy import assert_that

from lisa import commands, notifier, schema
from lisa.messages import (
    MessageBase,
    SubTestMessage,
    TestResultMessage,
    TestRunMessage,
    TestStatus,
)
from lisa.notifier import Notifier
from lisa.notifiers.junit import JUnit, JUnitSchema
from lisa.util import LisaException
from lisa.util.parallel import Task, TaskManager


class NotifierFailureTestCase(TestCase):
    def test_aggregate_errors_service_base_message_subscribers(self) -> None:
        specific = Mock()
        specific._received_message.side_effect = LisaException("specific failure")
        base = Mock()
        base._received_message.side_effect = LisaException("base failure")
        last = Mock()
        with patch.object(
            notifier,
            "_messages",
            {TestResultMessage: [specific], MessageBase: [base, last]},
        ), self.assertRaises(LisaException) as raised:
            notifier._notify(TestResultMessage())
        self.assertIn("specific failure", str(raised.exception))
        self.assertIn("base failure", str(raised.exception))
        last._received_message.assert_called_once()

    def test_normal_notifier_errors_keep_fail_fast_behavior(self) -> None:
        specific = Mock()
        specific._received_message.side_effect = LisaException("specific failure")
        base = Mock()
        with patch.object(notifier, "_aggregate_errors", False), patch.object(
            notifier,
            "_messages",
            {TestResultMessage: [specific], MessageBase: [base]},
        ), self.assertRaisesRegex(LisaException, "specific failure"):
            notifier._notify(TestResultMessage())
        base._received_message.assert_not_called()

    def setUp(self) -> None:
        scope = patch.object(notifier, "_aggregate_errors", True)
        scope.start()
        self.addCleanup(scope.stop)

    def test_flush_drains_all_errors_and_finishes_remaining_messages(self) -> None:
        manager = TaskManager[None](max_workers=1)
        finished: List[str] = []

        def fail(message: str) -> None:
            raise LisaException(message)

        with manager, patch.object(notifier, "_message_manager", manager):
            for index, message in enumerate(("first failure", "second failure")):
                manager.submit_task(Task(index, partial(fail, message), None))
            manager.submit_task(Task(2, lambda: finished.append("last message"), None))
            with self.assertRaises(LisaException) as raised:
                notifier.flush_notifications()
            self.assertIn("first failure", str(raised.exception))
            self.assertIn("second failure", str(raised.exception))
            self.assertEqual(["last message"], finished)
            notifier.flush_notifications()

    def test_flush_reports_all_failed_subscribers_before_finalization(self) -> None:
        manager = TaskManager[None](max_workers=1)
        first = Mock()
        first._received_message.side_effect = LisaException("first subscriber")
        second = Mock()
        second._received_message.side_effect = LisaException("second subscriber")
        last = Mock()
        with manager, patch.object(notifier, "_message_manager", manager), patch.object(
            notifier, "_messages", {TestRunMessage: [first, second, last]}
        ):
            notifier.notify(TestRunMessage())
            with self.assertRaises(LisaException) as raised:
                notifier.flush_notifications()
            self.assertIn("first subscriber", str(raised.exception))
            self.assertIn("second subscriber", str(raised.exception))
            last._received_message.assert_called_once()
            notifier.flush_notifications()

    def test_notifiers_finalize_even_when_flush_fails(self) -> None:
        output = Mock()
        with patch.object(notifier, "_notifiers", [output]), patch.object(
            notifier, "flush_notifications", side_effect=LisaException("flush failed")
        ):
            with self.assertRaisesRegex(LisaException, "flush failed"):
                notifier.finalize()
        output.finalize.assert_called_once_with()

    def test_cli_finalization_preserves_run_errors_and_always_runs_hooks(self) -> None:
        for original in (None, LisaException("run failed"), KeyboardInterrupt()):
            with self.subTest(original=original):
                failure = LisaException("notification failed")
                with patch.object(
                    commands.RunbookBuilder, "from_path"
                ) as builder, patch.object(commands, "RootRunner"), patch.object(
                    commands.asyncio, "run", side_effect=original
                ), patch.object(
                    commands.notifier, "notify"
                ), patch.object(
                    commands.notifier, "finalize", side_effect=failure
                ), patch.object(
                    commands, "run_finalize"
                ) as finalize, patch.object(
                    commands, "enable_console_timestamp"
                ), patch.object(
                    commands, "_get_init_logger"
                ):
                    builder.return_value.partial_resolve.return_value = None
                    expected = original if original is not None else failure
                    with self.assertRaises(type(expected)) as raised:
                        commands.run(Namespace(runbook="runbook.yml", variables=[]))
                    self.assertIs(expected, raised.exception)
                    finalize.assert_called_once_with()


class MockNotifierA(Notifier):
    """Mock notifier with tracking capabilities"""

    # Class-level list to track the order of message reception
    call_order: List[str] = []

    @classmethod
    def type_name(cls) -> str:
        return "MockNotifierA"

    @classmethod
    def type_schema(cls) -> Type[schema.TypedSchema]:
        return schema.Notifier

    def __init__(self, runbook: schema.TypedSchema) -> None:
        super().__init__(runbook=runbook)
        self.received_messages: List[MessageBase] = []

    def _subscribed_message_type(self) -> List[Type[MessageBase]]:
        return [TestRunMessage, MessageBase]

    def _received_message(self, message: MessageBase) -> None:
        self.received_messages.append(message)
        MockNotifierA.call_order.append("A")


class MockNotifierB(Notifier):
    """Another mock notifier with tracking capabilities"""

    # Class-level list to track the order of message reception
    call_order: List[str] = []

    @classmethod
    def type_name(cls) -> str:
        return "MockNotifierB"

    @classmethod
    def type_schema(cls) -> Type[schema.TypedSchema]:
        return schema.Notifier

    def __init__(self, runbook: schema.TypedSchema) -> None:
        super().__init__(runbook=runbook)
        self.received_messages: List[MessageBase] = []

    def _subscribed_message_type(self) -> List[Type[MessageBase]]:
        return [TestRunMessage, MessageBase]

    def _received_message(self, message: MessageBase) -> None:
        self.received_messages.append(message)
        MockNotifierB.call_order.append("B")


class NotifierPriorityTestCase(TestCase):
    def setUp(self) -> None:
        """Reset the global notifier state before each test"""
        # Clear the global notifier lists
        notifier._notifiers.clear()
        notifier._messages.clear()

        # Reset call order tracking
        MockNotifierA.call_order.clear()
        MockNotifierB.call_order.clear()

    def tearDown(self) -> None:
        """Clean up after each test"""
        notifier._notifiers.clear()
        notifier._messages.clear()
        MockNotifierA.call_order.clear()
        MockNotifierB.call_order.clear()

    def _verify_priority_ordering(
        self,
        priority_a: int,
        priority_b: int,
        expected_first_name: str,
        expected_second_name: str,
        expected_first_priority: int,
        expected_second_priority: int,
        message_type: Type[MessageBase],
    ) -> None:
        """
        Helper method to verify notifier priority ordering.

        Args:
            priority_a: Priority value for MockNotifierA
            priority_b: Priority value for MockNotifierB
            expected_first_name: Expected class name of first notifier
            expected_second_name: Expected class name of second notifier
            expected_first_priority: Expected priority of first notifier
            expected_second_priority: Expected priority of second notifier
            message_type: Message type to check for subscription ordering
        """
        runbook_a = schema.Notifier(type="MockNotifierA", priority=priority_a)
        runbook_b = schema.Notifier(type="MockNotifierB", priority=priority_b)

        # Disable system notifiers for this test
        original_system_notifiers = notifier._system_notifiers
        notifier._system_notifiers = []

        try:
            # Initialize with both runbooks
            notifier.initialize([runbook_a, runbook_b])

            # Verify that _notifiers list is ordered by priority
            assert_that(notifier._notifiers).is_length(2)
            assert_that(notifier._notifiers[0].runbook.priority).is_equal_to(
                expected_first_priority
            )
            assert_that(notifier._notifiers[1].runbook.priority).is_equal_to(
                expected_second_priority
            )
            assert_that(notifier._notifiers[0].__class__.__name__).is_equal_to(
                expected_first_name
            )
            assert_that(notifier._notifiers[1].__class__.__name__).is_equal_to(
                expected_second_name
            )

            # Verify that message type subscriptions are also ordered
            assert_that(notifier._messages[message_type]).is_length(2)
            assert_that(
                notifier._messages[message_type][0].runbook.priority
            ).is_equal_to(expected_first_priority)
            assert_that(
                notifier._messages[message_type][1].runbook.priority
            ).is_equal_to(expected_second_priority)

        finally:
            notifier._system_notifiers = original_system_notifiers

    def test_notifier_priority_ordering_low_first(self) -> None:
        """Test that notifiers are ordered by priority (lower priority first)"""
        self._verify_priority_ordering(
            priority_a=10,
            priority_b=20,
            expected_first_name="MockNotifierA",
            expected_second_name="MockNotifierB",
            expected_first_priority=10,
            expected_second_priority=20,
            message_type=TestRunMessage,
        )

    def test_notifier_priority_ordering_high_first(self) -> None:
        """Test that higher priority numbers come after lower priority numbers"""
        self._verify_priority_ordering(
            priority_a=100,
            priority_b=50,
            expected_first_name="MockNotifierB",
            expected_second_name="MockNotifierA",
            expected_first_priority=50,
            expected_second_priority=100,
            message_type=MessageBase,
        )

    def test_notifier_priority_same_priority(self) -> None:
        """Test that notifiers with the same priority maintain insertion order"""
        # Create runbooks with the same priority
        runbook_a = schema.Notifier(type="MockNotifierA", priority=100)
        runbook_b = schema.Notifier(type="MockNotifierB", priority=100)

        # Disable system notifiers for this test
        original_system_notifiers = notifier._system_notifiers
        notifier._system_notifiers = []

        try:
            # Initialize with A first, B second
            notifier.initialize([runbook_a, runbook_b])

            # Verify that both notifiers are present
            assert_that(notifier._notifiers).is_length(2)
            assert_that(notifier._notifiers[0].runbook.priority).is_equal_to(100)
            assert_that(notifier._notifiers[1].runbook.priority).is_equal_to(100)

            # With stable sort, insertion order should be maintained
            assert_that(notifier._notifiers[0].__class__.__name__).is_equal_to(
                "MockNotifierA"
            )
            assert_that(notifier._notifiers[1].__class__.__name__).is_equal_to(
                "MockNotifierB"
            )

        finally:
            notifier._system_notifiers = original_system_notifiers

    def test_notifier_default_priority(self) -> None:
        """Test that default priority is 100 as per schema"""
        # Create runbook without specifying priority (should default to 100)
        runbook = schema.Notifier(type="MockNotifierA")

        assert_that(runbook.priority).is_equal_to(100)


class JUnitRetryTestCase(TestCase):
    def test_terminal_status_correction_preserves_attempt_subtests(self) -> None:
        with TemporaryDirectory() as temp_dir:
            junit = JUnit(JUnitSchema(type="junit", append_message_id=False))
            junit._testsuites = ET.Element("testsuites")
            junit._xml_tree = ET.ElementTree(junit._testsuites)
            junit._testsuites_info = {}
            junit._testcases_info = {}
            junit._report_path = Path(temp_dir) / "results.xml"
            timestamp = datetime.now(timezone.utc)

            def result(
                status: TestStatus, elapsed: float, message: str = ""
            ) -> TestResultMessage:
                return TestResultMessage(
                    id_="test-id",
                    name="test_case",
                    status=status,
                    message=message,
                    suite_full_name="suite",
                    time=timestamp,
                    elapsed=elapsed,
                )

            junit._test_case_running(result(TestStatus.QUEUED, 0))
            junit._test_case_running(result(TestStatus.RUNNING, 0))
            junit._sub_test_case_running(
                SubTestMessage(
                    id_="test-id",
                    name="subtest",
                    status=TestStatus.RUNNING,
                    time=timestamp,
                    elapsed=1,
                )
            )
            junit._sub_test_case_completed(
                SubTestMessage(
                    id_="test-id",
                    name="subtest",
                    status=TestStatus.PASSED,
                    time=timestamp,
                    elapsed=2,
                    subtest_duration=1,
                )
            )
            junit._test_case_completed(result(TestStatus.PASSED, 3))
            junit._test_case_completed(
                result(TestStatus.FAILED, 3, "kernel panic correction")
            )

            suite = junit._testsuites_info["suite"]
            cases = list(suite.xml.findall("testcase"))
            self.assertEqual(2, len(cases))
            parent = next(case for case in cases if case.get("classname") == "suite")
            subtest = next(
                case for case in cases if case.get("classname") == "suite.test_case"
            )
            self.assertEqual("test_case", parent.get("name"))
            self.assertIsNotNone(parent.find("failure"))
            self.assertEqual("subtest", subtest.get("name"))
            self.assertEqual(2, suite.test_count)
            self.assertEqual(1, suite.failed_count)

            junit._test_case_running(result(TestStatus.QUEUED, 3))
            junit._test_case_running(result(TestStatus.RUNNING, 3))
            junit._test_case_completed(result(TestStatus.PASSED, 4))

            cases = list(suite.xml.findall("testcase"))
            self.assertEqual(3, len(cases))
            self.assertEqual(2, sum(case.get("classname") == "suite" for case in cases))
            self.assertEqual(3, suite.test_count)
