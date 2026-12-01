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
from typing import TextIO

VARIABLE = "DROMON_CHECK_NOTES_FD"
STREAM: ContextVar[TextIO | None] = ContextVar("check_notes", default=None)


@contextmanager
def channel() -> Generator[None]:
    value = os.environ.pop(VARIABLE, None)
    if value is None:
        yield
        return
    descriptor = int(value)
    os.set_inheritable(descriptor, False)
    with os.fdopen(os.dup(descriptor), "w", encoding="utf-8") as stream:
        token = STREAM.set(stream)
        try:
            yield
        finally:
            STREAM.reset(token)


def note(text: str) -> None:
    stream = STREAM.get()
    print(text, file=sys.stderr if stream is None else stream, flush=True)
