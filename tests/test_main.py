"""Tests for habit_goblin.main module."""

import pytest

from habit_goblin.main import main


def test_main_prints_greeting(capsys: pytest.CaptureFixture[str]) -> None:
    """Print the Habit Goblin greeting to standard output."""
    main()

    assert capsys.readouterr().out == "Hello from habit-goblin!\n"
