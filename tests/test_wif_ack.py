"""Tests for CHECK #4 multi-candidate GCP WIF admin-acknowledgment validation.

Mirrors the STS CHECK #2 multi-candidate behaviour (see test_aws_sts_ack.py): a
baseline at a major-version boundary (4.22) can upgrade to more than one target
(4.23 OR 5.0), and the WIF ack only needs to exist in ONE candidate directory.
The 5.x alternate IS a valid WIF candidate — managed-cluster-config publishes a
wif/{alternate}/ ack whose selector matches the 4.x baseline (e.g. wif/5.0/ carries
baseline 4.22 + upgradeable-to v5.0). The per-directory validator is stubbed so no
network/MCC access is used.
"""

from tests.conftest import gap_gcp_wif as wif


def _dir_result(candidate_minor, valid, errors=None, actual_baseline="4.22"):
    """Build the dict shape _validate_wif_ack_directory returns."""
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
    """Patch _validate_wif_ack_directory to return canned results per minor."""
    calls = []

    def _fake(candidate_minor, expected_baseline):
        calls.append(candidate_minor)
        return results_by_minor[candidate_minor]

    monkeypatch.setattr(wif, "_validate_wif_ack_directory", _fake)
    return calls


def test_satisfied_by_5x_alternate_candidate(monkeypatch):
    # 4.22 → 4.23: wif/4.23 is missing, but the 5.0 alternate ack (wif/5.0, which
    # carries baseline 4.22) validates. CHECK #4 must PASS via the 5.0 fallback,
    # exactly like STS. 5.0 is a real WIF candidate, not excluded.
    calls = _stub_dirs(
        monkeypatch,
        {
            "4.23": _dir_result("4.23", False, ["config.yaml not found"]),
            "5.0": _dir_result("5.0", True),
        },
    )
    result = wif._validate_wif_ack("4.22", "4.23", "4.22")
    assert result["status"] == "PASS"
    assert result["satisfied_by"] == "5.0"
    assert result["candidate_minors"] == ["4.23", "5.0"]
    assert calls == ["4.23", "5.0"]


def test_target_directory_short_circuits(monkeypatch):
    # 4.22 → 4.23: wif/4.23 validates, so the 5.0 alternate is never probed.
    calls = _stub_dirs(monkeypatch, {"4.23": _dir_result("4.23", True)})
    result = wif._validate_wif_ack("4.22", "4.23", "4.22")
    assert result["status"] == "PASS"
    assert result["satisfied_by"] == "4.23"
    assert result["candidate_minors"] == ["4.23", "5.0"]
    assert calls == ["4.23"]  # short-circuited, 5.0 not checked


def test_target_directory_passes(monkeypatch):
    # Ordinary minor (4.21 → 4.22): single candidate, PASS when the ack validates.
    _stub_dirs(monkeypatch, {"4.22": _dir_result("4.22", True)})
    result = wif._validate_wif_ack("4.21", "4.22", "4.21")
    assert result["status"] == "PASS"
    assert result["satisfied_by"] == "4.22"
    assert result["candidate_minors"] == ["4.22"]
    assert result["errors"] == []


def test_all_candidates_fail_aggregates_prefixed_errors(monkeypatch):
    # 4.22 → 4.23: neither wif/4.23 nor wif/5.0 validates → FAIL with per-directory
    # prefixed errors so the report shows which candidate each failure came from.
    _stub_dirs(
        monkeypatch,
        {
            "4.23": _dir_result("4.23", False, ["config.yaml not found"]),
            "5.0": _dir_result("5.0", False, ["config.yaml not found"]),
        },
    )
    result = wif._validate_wif_ack("4.22", "4.23", "4.22")
    assert result["status"] == "FAIL"
    assert result["valid"] is False
    assert result["satisfied_by"] is None
    assert result["candidate_minors"] == ["4.23", "5.0"]
    assert "wif/4.23/: config.yaml not found" in result["errors"]
    assert "wif/5.0/: config.yaml not found" in result["errors"]


def test_single_candidate_keeps_flat_errors(monkeypatch):
    # Missing ack → FAIL with the flat (unprefixed) error list for a single dir.
    _stub_dirs(
        monkeypatch,
        {"4.22": _dir_result("4.22", False, ["config.yaml not found"])},
    )
    result = wif._validate_wif_ack("4.21", "4.22", "4.21")
    assert result["status"] == "FAIL"
    assert result["valid"] is False
    assert result["satisfied_by"] is None
    assert result["candidate_minors"] == ["4.22"]
    assert result["errors"] == ["config.yaml not found"]
    assert not any(e.startswith("wif/") for e in result["errors"])
