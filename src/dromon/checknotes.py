"""Daemon-authored preflight notes on a descriptor closed in engine children.

The client screens this channel too. Standard streams remain untrusted. This is
source separation within the process tree, not authentication against unrelated
processes running as the operator's user.
"""

import os
import sys
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from typing import BinaryIO

VARIABLE = "DROMON_CHECK_NOTES_FD"
LIMIT = 65536
OVERSIZED = b"dromond: engine check diagnostic withheld, notes oversized\n"


@dataclass
class _Sink:
    stream: BinaryIO
    used: int = 0
    oversized: bool = False
    lock: Lock = field(default_factory=Lock)

    def write(self, text: str) -> None:
        with self.lock:
            if self.oversized:
                return
            # Bound encoding allocation too. UTF-8 needs at most four bytes per
            # character. A character count above the byte budget cannot fit.
            record = (text + "\n").encode("utf-8") if len(text) < LIMIT else None
            if record is None or len(record) > LIMIT - self.used:
                self.oversized = True
                self.stream.seek(0)
                self.stream.truncate(0)
                self.stream.write(OVERSIZED)
            else:
                self.stream.write(record)
                self.used += len(record)
            self.stream.flush()


STREAM: ContextVar[_Sink | None] = ContextVar("check_notes", default=None)


@contextmanager
def channel() -> Generator[None]:
    value = os.environ.pop(VARIABLE, None)
    if value is None:
        yield
        return
    descriptor = int(value)
    os.set_inheritable(descriptor, False)
    with os.fdopen(os.dup(descriptor), "wb") as stream:
        token = STREAM.set(_Sink(stream))
        try:
            yield
        finally:
            STREAM.reset(token)


def note(text: str) -> None:
    stream = STREAM.get()
    if stream is None:
        print(text, file=sys.stderr, flush=True)
    else:
        stream.write(text)
