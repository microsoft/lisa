# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import re
import shlex
from pathlib import Path

from lisa.util import LisaException

SUPPORTED_DISTROS = (
    "ubuntu",
    "debian",
    "rhel",
    "sles",
    "sles_sap",
    "ol",
    "almalinux",
    "rocky",
)


def validate_kernel_request(value: str) -> str:
    value = value.strip()
    if value.lower() in ("", "default"):
        return ""
    if not re.fullmatch(
        r"(?:latest_[0-9]+\.[0-9]+|[0-9]+\.[0-9]+\.[0-9]+[a-zA-Z0-9.+_-]*)"
        r"(?:-azure|-generic|-cloud-amd64|-amd64|-default|-uek)?",
        value,
    ):
        raise LisaException(
            "asr_required_kernel must be default, an exact kernel release, "
            "or latest_<major.minor> with an optional kernel flavor"
        )
    return value


def kernel_install_script(distro: str, requested: str) -> str:
    if distro not in SUPPORTED_DISTROS:
        raise LisaException(f"Kernel preparation is not implemented for {distro}")
    requested = validate_kernel_request(requested)
    if not requested:
        raise LisaException("Kernel preparation requires an explicit kernel")
    return f"set -- {shlex.quote(distro)} {shlex.quote(requested)}\n" + _INSTALL_SCRIPT


_INSTALL_SCRIPT = (
    Path(__file__).with_name("scripts") / "asr_540_install_kernel.sh"
).read_text(encoding="utf-8")
