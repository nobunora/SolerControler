from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo


class MonitorClock(Protocol):
    def now(self, timezone: ZoneInfo) -> datetime: ...

    def sleep(self, seconds: int) -> None: ...


class MonitorDevicePort(Protocol):
    def read_soc(self, csv_paths: list[Path]) -> Any: ...

    def apply_profile(self, *, profile: str, dynamic_forced_profile: bool, label: str) -> None: ...
