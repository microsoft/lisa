# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

import json
from typing import Any

from lisa import Logger


def log_event(log: Logger, event: str, **fields: Any) -> None:
    payload = {"event": event, **fields}
    log.info(f"WINRE_EVENT {json.dumps(payload, sort_keys=True, default=str)}")
