# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import argparse
import os
import re
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import List, Optional, Tuple


def _get_timeout(runner: Path, collection: str) -> int:
    timeout = 45
    settings = runner.parent / collection / "settings"
    if settings.exists():
        for line in settings.read_text(encoding="utf-8").splitlines():
            field, separator, value = line.partition("#")[0].partition("=")
            if separator and field.strip() == "timeout":
                value = value.strip()
                if not value.isdigit():
                    raise ValueError(
                        f"Invalid kselftest timeout in {settings}: {value}"
                    )
                timeout = int(value)
    return timeout


def _kill_session(session_id: int) -> None:
    # The harness changes process groups, so killing only the runner's group
    # misses orphaned children that still own its output pipe.
    cleanup_attempts = 10
    for attempt in range(cleanup_attempts + 1):
        members = []
        for stat_path in Path("/proc").glob("[0-9]*/stat"):
            try:
                stat = stat_path.read_bytes()
                fields = stat.rsplit(b")", 1)[1].split()
                # Field 20 counts threads, including workers of a zombie leader.
                if int(fields[3]) == session_id and (
                    fields[0] not in (b"Z", b"X", b"x") or int(fields[17]) > 1
                ):
                    members.append(int(stat_path.parent.name))
            except (FileNotFoundError, ProcessLookupError):
                # Processes can exit between listing /proc and reading stat.
                continue
        if not members:
            return
        if attempt == cleanup_attempts:
            raise RuntimeError(
                f"kselftest session {session_id} still has live processes: {members}"
            )
        for pid in members:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                continue
        # Allow exits, then rescan for children forked during the previous pass.
        time.sleep(0.05)


def _run_test(
    runner: Path, test: str, timeout: float, no_error_on_fail: bool
) -> Tuple[str, bool, Optional[Exception]]:
    timed_out = False
    execution_error: Optional[Exception] = None
    command = [str(runner)]
    if no_error_on_fail:
        command.append("-f")
    command.extend(["-t", test])
    # A regular file keeps leaked descriptors from blocking output collection.
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as output:
        process = subprocess.Popen(
            command,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            try:
                _kill_session(process.pid)
            except (OSError, RuntimeError) as error:
                execution_error = error
            try:
                process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired) as error:
                if execution_error is not None:
                    error.__cause__ = execution_error
                execution_error = error
                if isinstance(error, subprocess.TimeoutExpired):
                    timed_out = True
        output.seek(0)
        result = output.read()

    if execution_error is not None:
        return result, timed_out, execution_error

    # Older runners lack -f and can return KSFT_FAIL/KSFT_SKIP for TAP outcomes.
    test_exit = not no_error_on_fail and (
        (
            process.returncode == 1
            and re.search(r"^not ok\s+\d+\s+selftests:", result, re.MULTILINE)
        )
        or (
            process.returncode == 4
            and re.search(r"^ok\s+\d+\s+selftests:.*#\s*SKIP\b", result, re.MULTILINE)
        )
    )
    if not timed_out and process.returncode != 0 and not test_exit:
        execution_error = RuntimeError(
            f"kselftest runner failed for {test}, exit={process.returncode}:\n{result}"
        )
    elif not timed_out and not re.search(
        r"^(?:not ok|ok)\s+\d+\s+selftests:", result, re.MULTILINE
    ):
        execution_error = RuntimeError(
            f"kselftest runner produced no result for {test}:\n{result}"
        )
    return result, timed_out, execution_error


def run_tests(
    runner: Path,
    tests: List[str],
    result_file: Path,
    timeout: float,
    append: bool = False,
) -> None:
    deadline = time.monotonic() + timeout
    with result_file.open("a" if append else "w", encoding="utf-8") as log:
        # Installed shell runners advertise this optional flag in their usage.
        no_error_on_fail = b"--no-error-on-fail" in runner.read_bytes()
        for test in tests:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("kselftest execution exceeded its overall timeout")
            collection, name = test.split(":", 1)
            test_timeout = _get_timeout(runner, collection)
            # Give the upstream timeout time to report its own TAP result first.
            hard_timeout = (
                min(test_timeout + 10, remaining) if test_timeout else remaining
            )
            output, timed_out, execution_error = _run_test(
                runner, test, hard_timeout, no_error_on_fail
            )
            if timed_out:
                cleanup_result = (
                    "process-session cleanup or reaping failed"
                    if execution_error is not None
                    else "cleaned up its process session"
                )
                output += (
                    f"\n# LISA: kselftest runner did not finish within "
                    f"{hard_timeout:g} seconds; {cleanup_result}.\n"
                    f"not ok 1 selftests: {collection}: {name}"
                    f" # TIMEOUT {hard_timeout:g} seconds\n"
                )
            log.write(output)
            log.flush()
            print(output, end="", flush=True)
            if execution_error is not None:
                raise execution_error
            if timed_out and hard_timeout == remaining:
                raise TimeoutError("kselftest execution exceeded its overall timeout")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runner", type=Path, required=True)
    parser.add_argument("--result-file", type=Path, required=True)
    parser.add_argument("--timeout", type=float, required=True)
    parser.add_argument("--append", action="store_true")
    parser.add_argument("tests", nargs="+")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    run_tests(
        args.runner,
        args.tests,
        args.result_file,
        args.timeout,
        args.append,
    )


if __name__ == "__main__":
    main()
