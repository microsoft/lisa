# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

from unittest import TestCase
from unittest.mock import MagicMock, Mock, call, patch

from lisa.tools.ip import Ip
from lisa.tools.kill import Kill
from lisa.tools.pidof import Pidof
from lisa.util import LisaException
from lisa.util.constants import SIGINT
from lisa.util.process import ExecutableResult


class NtttcpDiscoveryTestCase(TestCase):
    warning = "/etc/sudoers.d/aad_admins:1:35: missing line terminator at end of file"

    def test_address_query_reads_only_interface_data(self) -> None:
        ip = Ip(Mock())
        output = (
            "3: enP28070s1: <BROADCAST,MULTICAST,SLAVE,UP,LOWER_UP> mtu 1500 "
            "qdisc mq master eth0 state UP group default qlen 1000\n"
            "    link/ether 00:22:48:7e:24:bb brd ff:ff:ff:ff:ff:ff\n"
            "    altname enP28070p0s2\n"
            "    inet 10.0.0.4/24 scope global enP28070s1\n"
            "       valid_lft forever preferred_lft forever"
        )
        result = ExecutableResult(output, self.warning, 0, "ip", "", 0)
        with patch.object(ip, "run", return_value=result) as run:
            self.assertEqual("00:22:48:7e:24:bb", ip.get_mac("enP28070s1"))
            self.assertEqual("10.0.0.4", ip.get_ip_address("enP28070s1"))
            self.assertEqual("10.0.0.4/24", ip.get_subnet_address("enP28070s1"))
        for call in run.call_args_list:
            self.assertFalse(call.kwargs.get("sudo", False))
            self.assertIs(call.kwargs["use_pty"], False)

    def test_pidof_separates_warning_and_handles_no_match(self) -> None:
        tool = Pidof(Mock())
        for code, output, expected in [
            (0, "3103\t3104\n", ["3103", "3104"]),
            (1, "", []),
        ]:
            with self.subTest(code=code), patch.object(
                tool,
                "run",
                return_value=ExecutableResult(
                    output, self.warning, code, "pidof", "", 0
                ),
            ) as run:
                self.assertEqual(expected, tool.get_pids("lagscope", sudo=True))
                self.assertTrue(run.call_args.kwargs["sudo"])
                self.assertIs(run.call_args.kwargs["use_pty"], False)

    def test_xdp_tcpdump_cleanup_signals_only_reported_pids(self) -> None:
        node = MagicMock()
        pidof = Pidof(node)
        kill = Kill(node)
        node.tools.__getitem__.side_effect = {Pidof: pidof}.__getitem__
        result = ExecutableResult("16103 15420", self.warning, 0, "pidof", "", 0)
        with patch.object(pidof, "run", return_value=result) as lookup, patch.object(
            kill, "by_pid"
        ) as signal:
            kill.by_name("tcpdump", SIGINT)
        lookup.assert_called_once_with(
            "tcpdump", force_run=True, sudo=True, use_pty=False
        )
        self.assertEqual(
            [call("16103", SIGINT, False), call("15420", SIGINT, False)],
            signal.call_args_list,
        )

    def test_cleanup_rejects_entire_malformed_pid_list_before_signaling(self) -> None:
        node = MagicMock()
        pidof = Pidof(node)
        kill = Kill(node)
        node.tools.__getitem__.return_value = pidof
        for invalid in [self.warning, "0", "-1", "\u0663"]:
            with self.subTest(token=invalid), patch.object(
                pidof,
                "run",
                return_value=ExecutableResult(f"3103 {invalid}", "", 0, "pidof", "", 0),
            ), patch.object(kill, "by_pid") as signal:
                with self.assertRaises(LisaException):
                    kill.by_name("lagscope")
                signal.assert_not_called()
