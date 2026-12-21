"""An in-memory kill switch."""

from __future__ import annotations

from dataclasses import dataclass

from tremor.killswitch import HaltFlag


@dataclass
class MemorySwitch:
    flag: HaltFlag | None = None
    error: Exception | None = None
    #: Turn the switch on once it has been read this many times.
    on_after_reads: int | None = None
    location: str = "ConfigMap memory/tremor-halt"
    reads: int = 0

    def read(self) -> HaltFlag | None:
        self.reads += 1
        if self.error is not None:
            raise self.error
        if self.on_after_reads is not None and self.reads > self.on_after_reads:
            return HaltFlag(reason="turned on mid-run")
        return self.flag

    def engage(self, flag: HaltFlag) -> HaltFlag | None:
        if self.error is not None:
            raise self.error
        if self.flag is not None:
            return self.flag
        self.flag = flag
        return None

    def clear(self) -> bool:
        if self.error is not None:
            raise self.error
        was, self.flag = self.flag, None
        return was is not None
