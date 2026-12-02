"""Check source-separated startup notes and descriptor confinement."""

import os
import sys
import tempfile

import pytest

from dromon import checknotes, spawn


def test_notes_descriptor_is_not_inherited_by_children(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with tempfile.TemporaryFile() as output:
        monkeypatch.setenv(checknotes.VARIABLE, str(output.fileno()))
        with checknotes.channel():
            assert checknotes.VARIABLE not in os.environ
            assert not os.get_inheritable(output.fileno())
            checknotes.note("own log replay note")
            child = spawn.run(
                [
                    sys.executable,
                    "-c",
                    f"import os; os.write({output.fileno()}, b'forged')",
                ],
                capture_output=True,
                timeout=10,
            )
            assert child.returncode != 0
        output.seek(0)
        assert output.read() == b"own log replay note\n"


def test_invalid_descriptor_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(checknotes.VARIABLE, "invalid")
    with pytest.raises(ValueError), checknotes.channel():
        pytest.fail("invalid descriptor was accepted")
    assert checknotes.VARIABLE not in os.environ


def test_closed_descriptor_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    with tempfile.TemporaryFile() as output:
        descriptor = os.dup(output.fileno())
    os.close(descriptor)
    monkeypatch.setenv(checknotes.VARIABLE, str(descriptor))
    with pytest.raises(OSError), checknotes.channel():
        pytest.fail("closed descriptor was accepted")


def test_preflight_descriptor_survives_only_the_explicit_start() -> None:
    with tempfile.TemporaryFile() as output:
        child = spawn.run(
            [
                sys.executable,
                "-c",
                "from dromon import checknotes; "
                "scope = checknotes.channel(); scope.__enter__(); "
                "checknotes.note('own replay'); scope.__exit__(None, None, None)",
            ],
            env={**os.environ, checknotes.VARIABLE: str(output.fileno())},
            pass_fds=(output.fileno(),),
            capture_output=True,
            timeout=10,
        )
        assert child.returncode == 0, child.stderr
        assert child.stdout == child.stderr == b""
        output.seek(0)
        assert output.read() == b"own replay\n"


@pytest.mark.parametrize("text", ["a" * 65536, "\u00e9" * 40000], ids=["ascii", "utf8"])
def test_oversized_writer_stops_at_limit(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    with tempfile.TemporaryFile() as output:
        monkeypatch.setenv(checknotes.VARIABLE, str(output.fileno()))
        with checknotes.channel():
            checknotes.note(text)
            assert os.fstat(output.fileno()).st_size <= 65536
            checknotes.note("must not follow oversized marker")
        output.seek(0)
        content = output.read()
        assert b"notes oversized" in content
        assert b"must not follow" not in content


def test_exact_writer_budget_and_multiple_notes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with tempfile.TemporaryFile() as output:
        monkeypatch.setenv(checknotes.VARIABLE, str(output.fileno()))
        with checknotes.channel():
            checknotes.note("a" * 65534)
            checknotes.note("")
            assert os.fstat(output.fileno()).st_size == 65536
            checknotes.note("overflow")
        output.seek(0)
        assert b"notes oversized" in output.read()


def test_concurrent_notes_share_the_byte_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    with tempfile.TemporaryFile() as output:
        monkeypatch.setenv(checknotes.VARIABLE, str(output.fileno()))
        with checknotes.channel(), ThreadPoolExecutor(max_workers=4) as workers:
            tasks = [
                workers.submit(copy_context().run, checknotes.note, "a" * 2000)
                for _ in range(40)
            ]
            for task in tasks:
                task.result(timeout=10)
            assert os.fstat(output.fileno()).st_size <= 65536
        output.seek(0)
        assert output.read() == checknotes.OVERSIZED
