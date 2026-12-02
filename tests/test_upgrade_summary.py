"""Bounded presentation keeps full upgrade validation and diagnostics available."""

import argparse
import contextlib
import io
import json
from pathlib import Path

import pytest

from dromon import cli, daemon, exits, upgrade
from dromon.model import State
from dromon.paths import ProjectPaths
from dromon.upgrade import Check, Outcome, Report


def test_unicode_summary_is_byte_bounded_and_verbose_keeps_every_byte() -> None:
    detail = "診断" * 10000
    check = Check("start", Outcome.FAIL, detail)
    assert len(upgrade.check_detail(check).encode()) <= 1024
    assert "--verbose" in upgrade.check_detail(check)
    assert upgrade.check_detail(check, verbose=True) == detail
    assert not Report((check,)).passed


@pytest.mark.parametrize("code", [0, 1])
def test_start_summary_names_profiles_and_role_overrides_without_hiding_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
) -> None:
    def start(*args: object, **kwargs: object) -> int:
        import sys

        for index in range(80):
            print(
                f"dromond: warning: Grok line line{index}, profile old{index}: repair "
                + "x" * 100,
                file=sys.stderr,
            )
        print(
            "dromond: role ops was changed by ana at now with overrides",
            file=sys.stderr,
        )
        if code:
            print("dromond: invalid configuration", file=sys.stderr)
        return code

    monkeypatch.setattr(daemon, "run", start)
    check, _ = upgrade.check_start(
        ProjectPaths(tmp_path, tmp_path / "state", tmp_path / "run")
    )
    assert check.outcome is (Outcome.WARN if code == 0 else Outcome.FAIL)
    if code == 0:
        summary = upgrade.check_detail(check)
        assert "dormant profiles 80" in summary
        assert "role overrides 1: ops" in summary
        assert "old0" in summary
    assert len(upgrade.check_detail(check).encode()) <= 1024
    assert "line79" in upgrade.check_detail(check, verbose=True)


def test_clear_held_and_floor_counts_remain_visible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert (
        upgrade.check_detail(upgrade.held_lines(State()))
        == "held 0, hibernated 0, retired 0"
    )

    def commit(*args: object) -> str:
        return "a" * 40

    def contains(*args: object) -> bool:
        return True

    def changes(*args: object) -> tuple[list[str], list[str]]:
        return [], []

    monkeypatch.setattr(upgrade, "_commit", commit)
    monkeypatch.setattr(upgrade, "_contains", contains)
    monkeypatch.setattr(upgrade, "placed_changes", changes)
    # A real repository supplies only the floor-table presence check.
    root = Path(__file__).resolve().parents[1]
    check = upgrade.check_floor(root, "HEAD")
    assert check.outcome is Outcome.PASS
    assert "newer floors 0, unknown floors 0" in upgrade.check_detail(check)


@pytest.mark.parametrize("verbose", [False, True])
def test_json_summary_and_verbose_share_validation_result(
    monkeypatch: pytest.MonkeyPatch,
    verbose: bool,
) -> None:
    report = Report((Check("start", Outcome.FAIL, "full " * 2000, "failed"),))

    def checks(*args: object, **kwargs: object) -> Report:
        return report

    monkeypatch.setattr(upgrade, "run_checks", checks)
    arguments = argparse.Namespace(
        from_log=Path("ignored"),
        project_file=None,
        from_commit=None,
        repository=None,
        root=None,
        json=True,
        verbose=verbose,
    )
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        result = cli._upgrade_check(arguments)  # pyright: ignore[reportPrivateUsage]
    document = json.loads(captured.getvalue())
    assert result == exits.FAILURE
    assert not document["passed"]
    assert document["checks"][0]["detail"] == ("full " * 2000 if verbose else "failed")
