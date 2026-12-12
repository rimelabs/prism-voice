"""One JSONL event log per voice session. Audio is logged as byte counts, never as data."""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import IO, Any


class EventLog:
    def __init__(self, directory: Path, name: str):
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.path = directory / f"{stamp}-{name}.jsonl"
        self._file: IO[str] | None = self.path.open("a", buffering=1)
        self._start = time.monotonic()

    def __call__(self, source: str, event: str, **fields: Any) -> None:
        if self._file is None:
            return
        record = {"t": round(time.monotonic() - self._start, 3), "src": source, "event": event}
        record.update(fields)
        self._file.write(json.dumps(record, default=str) + "\n")

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None
