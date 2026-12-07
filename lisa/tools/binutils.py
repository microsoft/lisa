# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.
from typing import cast

from lisa.executable import Tool
from lisa.operating_system import Posix


class _BinutilsTool(Tool):
    @property
    def can_install(self) -> bool:
        return True

    def _install(self) -> bool:
        cast(Posix, self.node.os).install_packages("binutils")
        return self._check_exists()


class Assembler(_BinutilsTool):
    @property
    def command(self) -> str:
        return "as"


class Linker(_BinutilsTool):
    @property
    def command(self) -> str:
        return "ld"
