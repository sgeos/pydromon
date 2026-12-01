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
