"""Tests for the GCP/WIF support predicate (common.is_gcp_supported).

GCP/WIF is supported for all 4.x and for 5.0; OpenShift 5.1+ is AWS/STS-only.
These guard the "enable 5.0 GCP" behaviour so it cannot silently regress to the
old "all 5.x is AWS/STS-only" rule.
"""

from common import is_gcp_supported, is_version_5x


def test_4x_supports_gcp():
    for minor in ("4.16", "4.21", "4.22", "4.23"):
        assert is_gcp_supported(minor) is True


def test_50_supports_gcp():
    assert is_gcp_supported("5.0") is True


def test_51_plus_is_aws_sts_only():
    for minor in ("5.1", "5.2", "5.10", "6.0"):
        assert is_gcp_supported(minor) is False


def test_unparseable_defaults_to_supported():
    # Fail-safe: unknown shape should check GCP rather than silently skip it.
    assert is_gcp_supported("") is True
    assert is_gcp_supported("nightly") is True
    assert is_gcp_supported("5") is True


def test_is_version_5x_still_literal():
    # is_version_5x stays a pure "major >= 5" check, decoupled from GCP support.
    assert is_version_5x("5.0") is True
    assert is_version_5x("5.1") is True
    assert is_version_5x("4.22") is False
