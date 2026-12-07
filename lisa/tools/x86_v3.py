# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
from pathlib import Path
from uuid import uuid4

from lisa.executable import Tool
from lisa.tools.binutils import Assembler, Linker
from lisa.util import LisaException


class X86V3(Tool):
    """Verify x86-64-v3 glibc support and representative native instructions."""

    @property
    def command(self) -> str:
        return "/lib64/ld-linux-x86-64.so.2"

    def verify_userspace_execution(self) -> None:
        # The loader lists hwcaps directories even when the CPU cannot use them.
        # Match the support marker, not just the directory name. This checks the
        # full v3 level; the probes below exercise only selected instructions.
        result = self.run("--help", force_run=True, update_envs={"LC_ALL": "C"})
        result.assert_exit_code(message="Could not query glibc hardware capabilities")
        if "x86-64-v3 (supported" not in result.stdout:
            raise LisaException("glibc did not report x86-64-v3 as supported")

        assembler = self.node.tools[Assembler]
        linker = self.node.tools[Linker]
        work = self.get_tool_path() / uuid4().hex
        self.node.shell.mkdir(work, mode=0o700)
        try:
            self.node.shell.copy(Path(__file__).with_suffix(".s"), work / "probe.s")
            # Build a separate executable per family so even a SIGILL, which
            # terminates the probe before it can report a result, identifies
            # which family failed.
            for group in ("AVX2", "FMA", "BMI2"):
                assembler.run(
                    f"--64 --defsym {group}=1 -o probe.o probe.s",
                    cwd=work,
                    force_run=True,
                    expected_exit_code=0,
                    expected_exit_code_failure_message=f"Could not assemble {group}",
                )
                linker.run(
                    "-o probe probe.o",
                    cwd=work,
                    force_run=True,
                    expected_exit_code=0,
                    expected_exit_code_failure_message=f"Could not link {group} probe",
                )
                result = self.node.execute(
                    "ulimit -c 0 && exec ./probe", shell=True, cwd=work
                )
                if result.exit_code:
                    reason = {
                        1: "the instruction ran but returned the wrong result",
                        126: "the probe could not be executed; check execute permissions",
                        127: "the shell could not find ./probe; "
                        "the instruction was not tested",
                        132: "the guest rejected the instruction (SIGILL)",
                        -4: "the guest rejected the instruction (SIGILL)",
                    }.get(result.exit_code, "the probe exited unexpectedly")
                    raise LisaException(
                        f"{group}: {reason} (exit code {result.exit_code})."
                    )
        finally:
            self.node.shell.remove(work, recursive=True)
