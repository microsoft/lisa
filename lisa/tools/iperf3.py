# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
import json
import re
import time
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Pattern, Type, cast

from retry import retry

from lisa.executable import Tool
from lisa.messages import (
    MetricRelativity,
    NetworkTCPPerformanceMessage,
    NetworkUDPPerformanceMessage,
    TransportProtocol,
    create_perf_message,
    send_unified_perf_message,
)
from lisa.operating_system import CBLMariner, Posix, Ubuntu
from lisa.tools import Cat
from lisa.util import (
    LisaException,
    LisaVersionInfo,
    check_till_timeout,
    constants,
    get_matched_str,
    parse_version,
)
from lisa.util.perf_timer import create_timer
from lisa.util.process import ExecutableResult, Process

from .firewall import Firewall
from .gcc import Gcc
from .git import Git
from .ls import Ls
from .lsof import Lsof
from .make import Make

if TYPE_CHECKING:
    from lisa.testsuite import TestResult

IPERF_TCP_BUFFER_LENGTHS = [
    32,
    64,
    128,
    256,
    512,
    1024,
    2048,
    4096,
    8192,
    16384,
    32768,
    65536,
    131072,
    262144,
    524288,
    1048576,
]
IPERF_UDP_BUFFER_LENGTHS = [1024, 8192]
IPERF_TCP_CONCURRENCY = [1]
IPERF_UDP_CONCURRENCY = [
    1,
    2,
    4,
    8,
    16,
    32,
    64,
    128,
    256,
    512,
    1024,
]


class Iperf3(Tool):
    _repo = "https://github.com/esnet/iperf"
    # iperf 3.16 introduced a multi-threaded (thread-per-stream) model that
    # regressed UDP mode: with high stream counts (e.g. -P 64) the client
    # segfaults instead of emitting the JSON report the perf tests parse,
    # which makes the tests fail (Ubuntu 24.04 ships the affected 3.16). Those
    # threading crashes were fixed upstream in 3.18, so only 3.16-3.17 are
    # affected. Such a version is replaced by building a vetted, fixed release
    # (``_branch``) from source, which keeps the multi-threaded throughput
    # gains. Older single-threaded versions (< 3.16) and already-fixed ones
    # (>= 3.18) are kept as-is, so a source build only happens where needed.
    _first_multithreaded_version = "3.16.0"
    _first_fixed_version = "3.18.0"
    _branch = "3.21"
    # Matches the version in ``iperf 3.16 (cJSON 1.7.15)``.
    _version_pattern = re.compile(r"iperf\s+(\d+\.\d+(?:\.\d+)?)")
    _sender_pattern = re.compile(
        r"(([\w\W]*?)[SUM].* (?P<bandwidth>[0-9]+.[0-9]+)"
        r" Gbits/sec.*sender([\w\W]*?))",
        re.MULTILINE,
    )
    _receiver_pattern = re.compile(
        r"(([\w\W]*?)SUM.* (?P<bandwidth>[0-9]+.[0-9]+)"
        r" Gbits/sec.*receiver([\w\W]*?))",
        re.MULTILINE,
    )
    # warning: Report format (-f) flag ignored with JSON output (-J)\r\n{
    # ......
    # }\r\n}\r\niperf3: error - no error
    _json_pattern = re.compile(r"\{.*\}", re.DOTALL)

    @property
    def command(self) -> str:
        return "iperf3"

    @property
    def can_install(self) -> bool:
        return True

    @property
    def dependencies(self) -> List[Type[Tool]]:
        return [Git, Make, Gcc]

    def help(self) -> ExecutableResult:
        return self.run("-h", force_run=True)

    def get_version(self) -> Optional[LisaVersionInfo]:
        # ``iperf3 --version`` prints e.g. ``iperf 3.16 (cJSON 1.7.15)``.
        output = self.run("--version", force_run=True).stdout
        version_string = get_matched_str(output, self._version_pattern)
        if not version_string:
            return None
        return parse_version(version_string)

    def _is_buggy_multithreaded_version(self) -> bool:
        version = self.get_version()
        if version is None:
            # Could not determine the version; rebuild from source to be safe.
            self._log.debug(
                "Could not parse installed iperf3 version; "
                "installing a fixed build from source."
            )
            return True
        # Only 3.16-3.17 have the UDP threading segfault; 3.18+ fixed it
        # upstream, so a distro shipping a fixed release keeps its package and
        # no source build is triggered.
        return bool(
            parse_version(self._first_multithreaded_version)
            <= version
            < parse_version(self._first_fixed_version)
        )

    def _install(self) -> bool:
        posix_os: Posix = cast(Posix, self.node.os)
        try:
            posix_os.install_packages("iperf3")
        except Exception as e:
            self._log.debug(f"Failed to install iperf3 from package manager: {e}")
        install_from_src = False
        if self._check_exists():
            if "--logfile" not in self.help().stdout:
                install_from_src = True
            elif self._is_buggy_multithreaded_version():
                # The packaged iperf3 has the UDP multi-threading regression;
                # replace it with a known-good release built from source.
                install_from_src = True
        else:
            install_from_src = True
        if install_from_src:
            self._install_from_src()
        return self._check_exists()

    def run_as_server_async(
        self,
        port: int = 0,
        report_unit: str = "",
        report_periodic: int = 0,
        use_json_format: bool = False,
        one_connection_only: bool = False,
        daemon: bool = True,
        interface_ip: str = "",
        no_debug_log: bool = False,
    ) -> Process:
        # -s: run iperf3 as server mode
        # -D: run iperf3 as a daemon
        # -B: bind to a specific interface
        cmd = " -s"
        if daemon:
            cmd += " -D "
        if one_connection_only:
            cmd += " -1 "
        if use_json_format:
            cmd += " -J "
        if report_periodic:
            cmd += f" -i{report_periodic} "
        if report_unit:
            cmd += f" -f {report_unit} "
        if port:
            cmd += f" -p {port} "
        if interface_ip:
            cmd += f" -B {interface_ip} "
        process = self.node.execute_async(
            f"{self.command} {cmd}",
            shell=True,
            sudo=True,
            no_debug_log=no_debug_log,
        )
        if port:
            check_till_timeout(
                lambda: self.node.tools[Lsof].is_port_opened(port=port) is True,
                timeout_message=f"wait for {port} open",
            )
        return process

    def run_as_server(
        self,
        port: int = 0,
        report_unit: str = "",
        report_periodic: int = 0,
        use_json_format: bool = False,
        one_connection_only: bool = False,
        daemon: bool = True,
        no_debug_log: bool = False,
    ) -> None:
        # -s: run iperf3 as server mode
        # -D: run iperf3 as a daemon
        # -p: server port to listen on/connect to
        # -f: [kmgtKMGT] format to report: Kbits, Mbits, Gbits, Tbits
        # -i: seconds between periodic throughput reports
        # -1: handle one client connection then exit
        # -J: output in JSON format
        process = self.run_as_server_async(
            port,
            report_unit,
            report_periodic,
            use_json_format,
            one_connection_only,
            daemon,
            no_debug_log=no_debug_log,
        )
        process.wait_result(
            expected_exit_code=0,
            expected_exit_code_failure_message="fail to launch iperf3 server",
        )

    @retry(tries=10, delay=2)  # type: ignore
    def run_as_client_async(  # noqa: C901
        self,
        server_ip: str,
        bitrate: str = "",
        output_json: bool = False,
        report_periodic: int = 0,
        report_unit: str = "",
        port: int = 0,
        buffer_length: int = 0,
        log_file: str = "",
        run_time_seconds: int = 0,
        parallel_number: int = 0,
        client_ip: str = "",
        ip_version: str = "",
        udp_mode: bool = False,
        no_debug_log: bool = False,
    ) -> Process:
        # -c: run iperf3 as client mode, followed by iperf3 server ip address
        # -t: run iperf3 testing for given seconds
        # --logfile: save logs into specified file
        # -b, --bitrate #[KMG][/#]  target bitrate in bits/sec (0 for unlimited)
        # (default 1 Mbit/sec for UDP, unlimited for TCP)
        # (optional slash and packet count for burst mode)
        # -J: output in JSON format
        # -f: [kmgtKMGT] format to report: Kbits, Mbits, Gbits, Tbits
        # -i: seconds between periodic throughput reports
        # -l: length of buffer to read or write
        # (default 128 KB for TCP, dynamic or 1460 for UDP)
        # -p: server port to listen on/connect to
        # -P: number of parallel client streams to run
        # -4: only use IPv4
        # -6: only use IPv6

        # set runtime to infinite if run_time_seconds is not set
        if run_time_seconds <= 0:
            run_time = "inf"
        else:
            run_time = str(run_time_seconds)

        # setup iperf command parameters
        cmd = f"-t {run_time} -c {server_ip}"
        if udp_mode:
            cmd += " -u "
        if bitrate:
            cmd += f" -b {bitrate}"
        if output_json:
            cmd += " -J "
        if report_periodic:
            cmd += f" -i{report_periodic} "
        if report_unit:
            cmd += f" -f {report_unit} "
        if port:
            cmd += f" -p {port} "
        if parallel_number:
            cmd += f" -P {parallel_number}"
        if client_ip:
            cmd += f" -B {client_ip}"
        if buffer_length:
            cmd += f" -l {buffer_length} "
        if ip_version == "4":
            cmd += " -4 "
        if ip_version == "6":
            cmd += " -6 "
        if log_file:
            if self.node.shell.exists(self.node.get_pure_path(log_file)):
                self.node.shell.remove(self.node.get_pure_path(log_file))
            if "--logfile" not in self.help().stdout:
                self._install_from_src()
            cmd += f" --logfile {log_file}"

        process = self.node.execute_async(
            f"{self.command} {cmd}",
            shell=True,
            sudo=True,
            no_debug_log=no_debug_log,
        )

        if log_file:
            timeout = 20
            timer = create_timer()
            while timeout > timer.elapsed(False):
                if not self.node.tools[Ls].path_exists(log_file, sudo=True):
                    time.sleep(1)
                    continue
                cat = self.node.tools[Cat]
                iperf_log = cat.read(
                    log_file, sudo=True, force_run=True, no_debug_log=True
                )
                if "Connection refused" in iperf_log:
                    raise LisaException("connection refused by the iperf3 server")
                if "Connecting to host " in iperf_log:
                    return process
                time.sleep(1)
            raise LisaException("fail to launch iperf3 client.")

        # if output is json format, the output will be print after run time
        if not output_json:
            # IPerf output emits lines of the following form when it is running
            # 132.00-133.00 sec   167 MBytes  1.40 Gbits/sec    5    626 KBytes
            # check if stdout buffers contain "bits/sec" to determine if running
            process.wait_output("bits/sec")

        return process

    def run_as_client(
        self,
        server_ip: str,
        bitrate: str = "",
        output_json: bool = False,
        report_periodic: int = 0,
        report_unit: str = "",
        port: int = 0,
        buffer_length: int = 0,
        log_file: str = "",
        run_time_seconds: int = 10,
        parallel_number: int = 0,
        client_ip: str = "",
        ip_version: str = "",
        udp_mode: bool = False,
        no_debug_log: bool = False,
    ) -> ExecutableResult:
        process = self.run_as_client_async(
            server_ip,
            bitrate,
            output_json,
            report_periodic,
            report_unit,
            port,
            buffer_length,
            log_file,
            run_time_seconds,
            parallel_number,
            client_ip,
            ip_version,
            udp_mode,
            no_debug_log,
        )
        result = process.wait_result(
            expected_exit_code=0,
            expected_exit_code_failure_message="fail to launch iperf3 client",
            # The transfer duration excludes setup and the final result exchange.
            timeout=run_time_seconds + 60,
        )
        return result  # type: ignore

    def create_iperf_tcp_performance_message(
        self,
        server_result: str,
        client_result: str,
        buffer_length: int,
        connections_num: int,
        test_case_name: str,
        test_result: "TestResult",
    ) -> NetworkTCPPerformanceMessage:
        server_json = json.loads(self._pre_handle(server_result))
        client_json = json.loads(self._pre_handle(client_result))
        congestion_windowsize_kb_total: Decimal = Decimal(0)
        for client_interval in client_json["intervals"]:
            streams = client_interval["streams"]
            congestion_windowsize_kb_total += streams[0]["snd_cwnd"]
        other_fields: Dict[str, Any] = {}
        other_fields["tool"] = constants.NETWORK_PERFORMANCE_TOOL_IPERF
        other_fields["buffer_size_bytes"] = Decimal(buffer_length)
        other_fields["rx_throughput_in_gbps"] = (
            server_json["end"]["sum_received"]["bits_per_second"] / 1000000000
        )
        other_fields["tx_throughput_in_gbps"] = (
            client_json["end"]["sum_received"]["bits_per_second"] / 1000000000
        )
        other_fields["congestion_windowsize_kb"] = (
            congestion_windowsize_kb_total / len(client_json["intervals"]) / 1024
        )
        other_fields["connections_num"] = connections_num
        for client_stream in client_json["end"]["streams"]:
            other_fields["retransmitted_segments"] = client_stream["sender"][
                "retransmits"
            ]

        self._log.info(
            "iperf3 TCP result: "
            f"connections={connections_num}, "
            f"tx_throughput={other_fields['tx_throughput_in_gbps']} Gbps, "
            f"rx_throughput={other_fields['rx_throughput_in_gbps']} Gbps, "
            f"congestion_window="
            f"{other_fields['congestion_windowsize_kb']} KB, "
            f"retransmitted_segments="
            f"{other_fields.get('retransmitted_segments', 0)}, "
            f"buffer_size={buffer_length} bytes"
        )

        # Send unified performance messages
        self.send_iperf3_tcp_unified_perf_messages(
            other_fields,
            connections_num,
            test_case_name,
            test_result,
        )

        return create_perf_message(
            NetworkTCPPerformanceMessage,
            self.node,
            test_result,
            test_case_name,
            other_fields,
        )

    def create_iperf_udp_performance_message(
        self,
        server_result_list: List[ExecutableResult],
        client_result_list: List[ExecutableResult],
        buffer_length: int,
        connections_num: int,
        test_case_name: str,
        test_result: "TestResult",
    ) -> NetworkUDPPerformanceMessage:
        client_udp_lost_list: List[Decimal] = []
        client_intervals_throughput_list: List[Decimal] = []
        client_throughput_list: List[Decimal] = []
        for client_result_raw in client_result_list:
            # remove warning which will bring exception when load json
            # warning: UDP block size 8192 exceeds TCP MSS 1406, may result in fragmentation / drops # noqa: E501
            client_result = json.loads(self._pre_handle(client_result_raw.stdout))
            if (
                "sum" in client_result["end"].keys()
                and "lost_percent" in client_result["end"]["sum"].keys()
            ):
                client_udp_lost_list.append(
                    Decimal(client_result["end"]["sum"]["lost_percent"])
                )
                for client_interval in client_result["intervals"]:
                    client_intervals_throughput_list.append(
                        client_interval["sum"]["bits_per_second"]
                    )
                client_throughput_list.append(
                    (
                        Decimal(
                            sum(client_intervals_throughput_list)
                            / len(client_intervals_throughput_list)
                        )
                        / 1000000000
                    )
                )
        server_udp_lost_list: List[Decimal] = []
        server_intervals_throughput_list: List[Decimal] = []
        server_throughput_list: List[Decimal] = []
        for server_result_raw in server_result_list:
            server_result = json.loads(self._pre_handle(server_result_raw.stdout))
            if (
                "sum" in server_result["end"].keys()
                and "lost_percent" in server_result["end"]["sum"].keys()
            ):
                server_udp_lost_list.append(
                    Decimal(server_result["end"]["sum"]["lost_percent"])
                )
                for server_interval in server_result["intervals"]:
                    server_intervals_throughput_list.append(
                        server_interval["sum"]["bits_per_second"]
                    )
                server_throughput_list.append(
                    (
                        Decimal(
                            sum(server_intervals_throughput_list)
                            / len(server_intervals_throughput_list)
                        )
                        / 1000000000
                    )
                )

        other_fields: Dict[str, Any] = {}
        other_fields["tool"] = constants.NETWORK_PERFORMANCE_TOOL_IPERF
        other_fields["tx_throughput_in_gbps"] = Decimal(
            sum(client_throughput_list) / len(client_throughput_list)
        )
        other_fields["data_loss"] = Decimal(
            sum(client_udp_lost_list) / len(client_udp_lost_list)
        )
        other_fields["rx_throughput_in_gbps"] = Decimal(
            sum(server_throughput_list) / len(server_throughput_list)
        )
        other_fields["send_buffer_size"] = Decimal(buffer_length)
        other_fields["connections_num"] = connections_num

        self._log.info(
            "iperf3 UDP result: "
            f"connections={connections_num}, "
            f"tx_throughput={other_fields['tx_throughput_in_gbps']} Gbps, "
            f"rx_throughput={other_fields['rx_throughput_in_gbps']} Gbps, "
            f"data_loss={other_fields['data_loss']}%, "
            f"send_buffer_size={buffer_length} bytes"
        )

        # Send unified performance messages
        self.send_iperf3_udp_unified_perf_messages(
            other_fields,
            connections_num,
            test_case_name,
            test_result,
        )

        return create_perf_message(
            NetworkUDPPerformanceMessage,
            self.node,
            test_result,
            test_case_name,
            other_fields,
        )

    def _send_unified_perf_metrics(
        self,
        metrics: List[Dict[str, Any]],
        test_case_name: str,
        test_result: "TestResult",
        protocol_type: str,
    ) -> None:
        """Helper method to send unified performance metrics."""
        tool = constants.NETWORK_PERFORMANCE_TOOL_IPERF

        for metric in metrics:
            send_unified_perf_message(
                node=self.node,
                test_result=test_result,
                test_case_name=test_case_name,
                tool=tool,
                metric_name=metric["name"],
                metric_value=metric["value"],
                metric_unit=metric.get("unit", ""),
                metric_relativity=metric["relativity"],
                protocol_type=protocol_type,
            )

    def send_iperf3_tcp_unified_perf_messages(
        self,
        other_fields: Dict[str, Any],
        connections_num: int,
        test_case_name: str,
        test_result: "TestResult",
    ) -> None:
        """Send unified performance messages for TCP iperf3 metrics."""
        buffer_size = int(other_fields["buffer_size_bytes"])
        suffix = f"_conn_{connections_num}_buffer_{buffer_size}"

        metrics = [
            {
                "name": f"rx_throughput_in_gbps{suffix}",
                "value": float(other_fields["rx_throughput_in_gbps"]),
                "relativity": MetricRelativity.HigherIsBetter,
                "unit": "Gbps",
            },
            {
                "name": f"tx_throughput_in_gbps{suffix}",
                "value": float(other_fields["tx_throughput_in_gbps"]),
                "relativity": MetricRelativity.HigherIsBetter,
                "unit": "Gbps",
            },
            {
                "name": f"congestion_windowsize_kb{suffix}",
                "value": float(other_fields["congestion_windowsize_kb"]),
                "relativity": MetricRelativity.HigherIsBetter,
                "unit": "KB",
            },
            {
                "name": f"retransmitted_segments{suffix}",
                "value": float(other_fields["retransmitted_segments"]),
                "relativity": MetricRelativity.LowerIsBetter,
                "unit": "",
            },
        ]

        self._send_unified_perf_metrics(
            metrics, test_case_name, test_result, TransportProtocol.Tcp
        )

    def send_iperf3_udp_unified_perf_messages(
        self,
        other_fields: Dict[str, Any],
        connections_num: int,
        test_case_name: str,
        test_result: "TestResult",
    ) -> None:
        """Send unified performance messages for UDP iperf3 metrics."""
        buffer_size = int(other_fields["send_buffer_size"])
        suffix = f"_conn_{connections_num}_buffer_{buffer_size}"

        metrics = [
            {
                "name": f"tx_throughput_in_gbps{suffix}",
                "value": float(other_fields["tx_throughput_in_gbps"]),
                "relativity": MetricRelativity.HigherIsBetter,
                "unit": "Gbps",
            },
            {
                "name": f"rx_throughput_in_gbps{suffix}",
                "value": float(other_fields["rx_throughput_in_gbps"]),
                "relativity": MetricRelativity.HigherIsBetter,
                "unit": "Gbps",
            },
            {
                "name": f"data_loss{suffix}",
                "value": float(other_fields["data_loss"]),
                "relativity": MetricRelativity.LowerIsBetter,
                "unit": "%",
            },
        ]

        self._send_unified_perf_metrics(
            metrics, test_case_name, test_result, TransportProtocol.Udp
        )

    def get_sender_bandwidth(self, result: str) -> Decimal:
        return self._get_bandwidth(result, self._sender_pattern)

    def get_receiver_bandwidth(self, result: str) -> Decimal:
        return self._get_bandwidth(result, self._receiver_pattern)

    def _initialize(self, *args: Any, **kwargs: Any) -> None:
        firewall = self.node.tools[Firewall]
        firewall.stop()

    def _install_dep_packages(self) -> None:
        if isinstance(self.node.os, CBLMariner):
            packages = ["binutils", "glibc-devel"]
            if self.node.os.information.version >= "4.0.0":
                # build-essential not available on Azure Linux 4.0
                packages.extend(["gcc", "make"])
            else:
                packages.append("build-essential")
            self.node.os.install_packages(packages)
        elif isinstance(self.node.os, Ubuntu):
            self.node.os.install_packages(["build-essential"])

    def _install_from_src(self) -> None:
        self._install_dep_packages()
        tool_path = self.get_tool_path()
        git = self.node.tools[Git]
        # Pin to a fixed upstream release so the built binary does not have the
        # UDP multi-threading segfault regression.
        git.clone(self._repo, tool_path, ref=self._branch)
        code_path = tool_path.joinpath("iperf")
        make = self.node.tools[Make]
        # Statically link libiperf into the iperf3 binary (``--disable-shared``)
        # so it never loads a mismatched distro ``libiperf.so``. Distros such as
        # Ubuntu 24.04 ship libiperf 3.16 in the multiarch directory
        # (``/usr/lib/<triplet>``), which the loader resolves ahead of the
        # ``/usr/local/lib`` copy built here. A newer binary loading the older
        # library misreads option flags (e.g. ``-D``/daemon is ignored), so the
        # server silently runs in the foreground and dies when its session
        # closes. A self-contained binary avoids this ABI conflict.
        self.node.execute(
            "./configure --disable-shared --enable-static", cwd=code_path
        ).assert_exit_code()
        make.make_install(code_path)
        self.node.execute(
            "ldconfig", sudo=True, cwd=code_path, shell=True
        ).assert_exit_code()
        self.node.execute(
            "ln -fs /usr/local/bin/iperf3 /usr/bin/iperf3", sudo=True, cwd=code_path
        ).assert_exit_code()

    def _get_bandwidth(self, result: str, pattern: Pattern[str]) -> Decimal:
        matched = pattern.match(result)
        assert matched, "fail to get bandwidth"
        return Decimal(matched.group("bandwidth"))

    def _pre_handle(self, result: str) -> str:
        result = result.replace("-nan", "0")
        result_matched = get_matched_str(result, self._json_pattern)
        if not result_matched:
            raise LisaException(
                "failed to find JSON in iperf3 output; the client may have "
                "crashed (e.g. segmentation fault) instead of reporting "
                f"results: {result}"
            )
        return result_matched
