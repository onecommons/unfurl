from typing import Literal

import pytest

from .conftest import skip_if_galaxy_is_down

BUSY = (
    "ERROR! Error when finding available api versions from default (https://galaxy.ansible.com)"
    " (HTTP Code: 503, Message: Service Unavailable)"
)
UNREACHABLE = (
    "ERROR! Unknown error when attempting to call Galaxy at 'https://galaxy.ansible.com/api/':"
    " <urlopen error [Errno 61] Connection refused>"
)
NOT_FOUND = BUSY.replace("503", "404")


def _report(outcome: Literal["passed", "failed"], log: str, error: str = "") -> pytest.TestReport:
    where = ("tests/test_a.py", 1, "test_a")
    sections = [("Captured log call", log)]
    return pytest.TestReport("test_a", where, {}, outcome, error, "call", sections)


@pytest.mark.parametrize("message", [BUSY, UNREACHABLE])
def test_a_failure_is_skipped_if_galaxy_is_down(message: str) -> None:
    for report in (_report("failed", f"stderr: {message}"), _report("failed", "", message)):
        skip_if_galaxy_is_down(report)
        assert report.skipped
        assert "Ansible Galaxy is down" in report.longreprtext


@pytest.mark.parametrize("message", ["", NOT_FOUND, "assert 1 == 2"])
def test_other_failures_still_fail(message: str) -> None:
    report = _report("failed", message, message)
    skip_if_galaxy_is_down(report)
    assert report.failed


def test_a_test_that_passes_isnt_skipped() -> None:
    report = _report("passed", BUSY)
    skip_if_galaxy_is_down(report)
    assert report.passed
