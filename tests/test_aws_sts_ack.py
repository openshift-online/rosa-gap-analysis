"""Tests for CHECK #2 multi-candidate STS admin-acknowledgment validation.

A baseline at a major-version boundary (e.g., 4.22) can upgrade to more than one
target (4.23 OR 5.0). CHECK #2 PASSes if the admin ack is present in ANY candidate
directory. These tests drive `_validate_sts_ack` with a stubbed per-directory
validator so no network/MCC access is needed.
"""

import pytest

from tests.conftest import gap_aws_sts as sts


def _dir_result(candidate_minor, valid, errors=None, actual_baseline="4.22"):
    """Build the dict shape _validate_sts_ack_directory returns."""
    return {
        "candidate_minor": candidate_minor,
        "status": "PASS" if valid else "FAIL",
        "valid": valid,
        "expected_baseline": "4.22",
        "actual_baseline": actual_baseline,
        "files_checked": {"config.yaml": {"valid": valid}},
        "errors": list(errors or []),
    }


def _stub_dirs(monkeypatch, results_by_minor):
    """Patch _validate_sts_ack_directory to return canned results per minor."""
    calls = []

    def _fake(candidate_minor, expected_baseline):
        calls.append(candidate_minor)
        return results_by_minor[candidate_minor]

    monkeypatch.setattr(sts, "_validate_sts_ack_directory", _fake)
    return calls


def test_satisfied_by_alternate_candidate(monkeypatch):
    # 4.22 → 4.23: target dir missing the ack, but 5.0 has it → PASS via 5.0.
    _stub_dirs(
        monkeypatch,
        {
            "4.23": _dir_result("4.23", False, ["config.yaml not found"]),
            "5.0": _dir_result("5.0", True),
        },
    )
    result = sts._validate_sts_ack("4.22", "4.23", "4.22")
    assert result["status"] == "PASS"
    assert result["valid"] is True
    assert result["satisfied_by"] == "5.0"
    assert result["candidate_minors"] == ["4.23", "5.0"]
    assert result["errors"] == []


def test_satisfied_by_target_short_circuits(monkeypatch):
    # Target dir has the ack → PASS immediately, alternate not even consulted.
    calls = _stub_dirs(
        monkeypatch,
        {
            "4.23": _dir_result("4.23", True),
            "5.0": _dir_result("5.0", False, ["should not be reached"]),
        },
    )
    result = sts._validate_sts_ack("4.22", "4.23", "4.22")
    assert result["status"] == "PASS"
    assert result["satisfied_by"] == "4.23"
    assert calls == ["4.23"]  # short-circuited before 5.0


def test_all_candidates_fail_aggregates_per_directory(monkeypatch):
    # Neither candidate has the ack → FAIL with errors attributed to each dir.
    _stub_dirs(
        monkeypatch,
        {
            "4.23": _dir_result("4.23", False, ["config.yaml not found"]),
            "5.0": _dir_result("5.0", False, ["CloudCredential not found"]),
        },
    )
    result = sts._validate_sts_ack("4.22", "4.23", "4.22")
    assert result["status"] == "FAIL"
    assert result["valid"] is False
    assert result["satisfied_by"] is None
    assert "sts/4.23/: config.yaml not found" in result["errors"]
    assert "sts/5.0/: CloudCredential not found" in result["errors"]


def test_single_candidate_keeps_flat_errors(monkeypatch):
    # Ordinary minor (4.21 → 4.22): one candidate, errors stay unprefixed.
    _stub_dirs(
        monkeypatch,
        {"4.22": _dir_result("4.22", False, ["config.yaml not found"])},
    )
    result = sts._validate_sts_ack("4.21", "4.22", "4.21")
    assert result["status"] == "FAIL"
    assert result["candidate_minors"] == ["4.22"]
    assert result["errors"] == ["config.yaml not found"]
    assert not any(e.startswith("sts/") for e in result["errors"])
