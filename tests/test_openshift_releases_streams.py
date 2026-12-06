"""Regression tests for major-aware stable stream resolution (Python resolver).

Guards the failure seen in periodic-ci-openshift-online-rosa-gap-analysis-main-
periodics-nightly-5-0: with GA=5.0 the resolver took the z-stream path and looked
for 5.0.x in the hardcoded "4-stable" stream, so it reported
"No stable versions found for 5.0.x" even though 5-stable held 5.0.1 and 5.0.0.

All tests run offline against fixtures; no API is contacted.
"""

import email.message
import http.client
import io
import json
import re
import socket
from urllib.error import HTTPError, URLError

import pytest

import openshift_releases

from tests.fixtures.accepted_streams import (
    ACCEPTED_STREAMS,
    ACCEPTED_STREAMS_AT_GA,
    ACCEPTED_STREAMS_EMPTY_5,
    as_json,
)
from tests.fixtures.sippy_releases import (
    MIXED_PRODUCT_LATEST_GA,
    MIXED_PRODUCT_RELEASES,
    NO_OCP_GA_RELEASES,
)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Fail loudly if a resolver under test tries to reach the network."""
    def _blocked(*_args, **_kwargs):
        raise AssertionError("test attempted a network call")

    monkeypatch.setattr(openshift_releases, "urlopen", _blocked)


def _use_streams(monkeypatch, streams):
    monkeypatch.setattr(openshift_releases, "fetch_accepted_streams", lambda: streams)


# --- stream selection -------------------------------------------------------

@pytest.mark.parametrize("version,expected", [
    ("4.21", "4-stable"),
    ("4.22.21", "4-stable"),
    ("5.0", "5-stable"),
    ("5.0.1", "5-stable"),
    ("5.1.0-ec.1", "5-stable"),
])
def test_stable_stream_follows_major(version, expected):
    assert openshift_releases.stable_stream_for_version(version) == expected


@pytest.mark.parametrize("version,expected", [
    ("4.23", "4-dev-preview"),
    ("5.1", "5-dev-preview"),
])
def test_dev_preview_stream_follows_major(version, expected):
    assert openshift_releases.dev_preview_stream_for_version(version) == expected


# --- get_latest_ga_version: OCP-only selection ------------------------------
#
# Sippy's ga_dates is published for every product it tracks, so the resolver
# has to pick the OCP releases out of it. Guards the failure seen in
# periodic-ci-openshift-online-rosa-gap-analysis-main-periodics-nightly-4-19:
# logging-6.6 entered ga_dates and the whole key set was sorted as OpenShift
# versions, so resolution aborted on a release this repository never wanted.

def _use_releases(monkeypatch, payload):
    monkeypatch.setattr(openshift_releases, "fetch_sippy_releases", lambda: payload)


def test_latest_ga_ignores_other_products(monkeypatch):
    """The live mix: OCP 4.19/5.0, OCP Logging logging-6.6, OKD 5.0-okd."""
    _use_releases(monkeypatch, MIXED_PRODUCT_RELEASES)
    assert openshift_releases.get_latest_ga_version() == MIXED_PRODUCT_LATEST_GA


def test_latest_ga_selects_by_product_not_key_shape(monkeypatch):
    """A non-OCP release with a version-shaped key must still be excluded,
    which only the product metadata can decide."""
    _use_releases(monkeypatch, {
        "ga_dates": {"4.19": "2025-06-17", "9.9": "2026-01-01"},
        "release_attrs": {
            "4.19": {"product": "OCP"},
            "9.9": {"product": "OKD"},
        },
    })
    assert openshift_releases.get_latest_ga_version() == "4.19"


def test_latest_ga_orders_minors_numerically_not_lexically(monkeypatch):
    """4.9 sorts after 4.20 lexically; the numeric sort must still win."""
    _use_releases(monkeypatch, {"ga_dates": {"4.9": "d", "4.20": "d", "4.10": "d"}})
    assert openshift_releases.get_latest_ga_version() == "4.20"


def test_latest_ga_treats_a_payload_without_release_attrs_as_ocp(monkeypatch):
    """An older Sippy has no release_attrs; the major.minor guard alone
    decides, exactly as before this filter existed."""
    _use_releases(monkeypatch, {"ga_dates": {"4.19": "d", "5.0": "d"}})
    assert openshift_releases.get_latest_ga_version() == "5.0"


def test_latest_ga_ignores_a_three_component_key(monkeypatch, capsys):
    """A z-stream-shaped key is dotted digits, so it parses and sorts — and
    would then win `last` over the minor it belongs to, handing every caller a
    version it cannot use. Only major.minor is selected, and the key that was
    passed over is named rather than dropped in silence."""
    _use_releases(monkeypatch, {
        "ga_dates": {"4.21": "d", "4.21.3": "d"},
        "release_attrs": {"4.21": {"product": "OCP"}, "4.21.3": {"product": "OCP"}},
    })
    assert openshift_releases.get_latest_ga_version() == "4.21"

    line = _ignored_key_line(capsys.readouterr().err)
    assert "Ignored 1 of 2 ga_dates key(s) as non-OCP; 1 name(s) shown" in line
    assert _sample_names(line) == ["4.21.3"]


@pytest.mark.parametrize("key", ["4.21.3", "4", "4.21.", "4.21.3.1", "4.21\n"])
def test_latest_ga_fails_when_no_major_minor_key_remains(monkeypatch, capsys, key):
    """Off-shape keys are a safe failure, never a parse error and never a
    version: resolution stops with the same loud exit as a payload holding no
    OCP release at all. "4.21\\n" is the near-miss a `$`-anchored regex would
    have let through to int()."""
    _use_releases(monkeypatch, {"ga_dates": {key: "d"}})
    with pytest.raises(SystemExit) as exc:
        openshift_releases.get_latest_ga_version()
    assert exc.value.code == 1
    assert "No GA OCP versions found" in capsys.readouterr().err


def test_latest_ga_fails_when_no_ocp_release_has_ga(monkeypatch, capsys):
    """Fail loudly instead of handing back another product's version."""
    _use_releases(monkeypatch, NO_OCP_GA_RELEASES)
    with pytest.raises(SystemExit) as exc:
        openshift_releases.get_latest_ga_version()
    assert exc.value.code == 1
    assert "No GA OCP versions found" in capsys.readouterr().err


@pytest.mark.parametrize("payload,expected", [
    # Nothing to select from.
    ({}, []),
    ({"ga_dates": {}}, []),
    ({"ga_dates": {"logging-6.6": "d"}}, []),
    # release_attrs of the wrong type falls back to the major.minor guard...
    ({"ga_dates": {"4.19": "d"}, "release_attrs": "not-a-mapping"}, ["4.19"]),
    # ...and so does a single entry that is not an object.
    ({"ga_dates": {"4.19": "d"}, "release_attrs": {"4.19": "not-a-mapping"}}, ["4.19"]),
    # Only an ABSENT product is defaulted to OCP; a present one is obeyed
    # whatever its JSON type, so `false` is not read as "unset".
    ({"ga_dates": {"4.19": "d"}, "release_attrs": {"4.19": {}}}, ["4.19"]),
    ({"ga_dates": {"4.19": "d"}, "release_attrs": {"4.19": {"product": None}}}, ["4.19"]),
    ({"ga_dates": {"4.19": "d"}, "release_attrs": {"4.19": {"product": False}}}, []),
    # Degenerate keys are skipped, never fed to int().
    ({"ga_dates": {"4.19": "d", "": "d", "4.": "d", "4.x": "d"}}, ["4.19"]),
    # Dotted digits that are not major.minor are skipped as well: they parse,
    # so only the component count stops them sorting in beside the minors.
    ({"ga_dates": {"4.19": "d", "4.19.3": "d", "4": "d", "4.19.3.1": "d"}}, ["4.19"]),
    ({"ga_dates": {"4.19.3": "d"}}, []),
    # A trailing newline is the near-miss a `$`-anchored regex would accept;
    # the digit test rejects it, here as in jq.
    ({"ga_dates": {"4.19\n": "d"}}, []),
    # Non-ASCII digits are skipped too. str.isdigit() accepts them, and int()
    # accepts fullwidth ones while raising on a superscript, so without the
    # ASCII test this both diverges from jq's 48-57 check and can raise.
    ({"ga_dates": {"4.19": "d", "４.１９": "d", "4.1²": "d"}}, ["4.19"]),
    # A non-mapping ga_dates is ignored, not iterated: iterating the string
    # would offer its characters as versions and resolve "9".
    ({"ga_dates": "4.19"}, []),
    ({"ga_dates": ["4.19", "5.0"]}, []),
    ({"ga_dates": 5}, []),
])
def test_ocp_ga_versions_handles_an_unexpected_payload(payload, expected):
    """Selection must neither raise nor invent a version, whatever the payload:
    every key that reaches int() has been proved to be exactly two runs of
    ASCII digits first."""
    assert openshift_releases._ocp_ga_versions(payload) == expected


# --- the ignored-key diagnostic ---------------------------------------------
#
# The product filter drops keys in silence, so the 5.0 nightly resolved a GA
# version while never naming logging-6.6 — the key its predecessors died on.
# One bounded line now records what was dropped, on the success path as much
# as the failure one, so the artifact explains the shape of the input.

_IGNORED_MARKER = "ga_dates key(s) as non-OCP"


def _ignored_key_line(err):
    """Return the single ignored-key diagnostic from stderr, or None."""
    lines = [line for line in err.splitlines() if _IGNORED_MARKER in line]
    assert len(lines) <= 1, f"expected at most one ignored-key line, got {lines}"
    return lines[0] if lines else None


def _sample_names(line):
    """The key names a diagnostic line lists, in order."""
    return line.split("shown: ", 1)[1].split(", ")


def test_latest_ga_names_ignored_keys_on_the_success_path(monkeypatch, capsys):
    """The live mix resolves normally AND says what it skipped."""
    _use_releases(monkeypatch, MIXED_PRODUCT_RELEASES)
    assert openshift_releases.get_latest_ga_version() == MIXED_PRODUCT_LATEST_GA

    err = capsys.readouterr().err
    line = _ignored_key_line(err)
    assert line is not None, "a resolved GA must still explain the input shape"
    assert "Ignored 1 of 3 ga_dates key(s) as non-OCP; 1 name(s) shown" in line
    assert _sample_names(line) == ["logging-6.6"]
    # GA dates are response values; only key names may be logged.
    assert not any(value in err for value in MIXED_PRODUCT_RELEASES["ga_dates"].values())


def test_latest_ga_logs_nothing_when_every_key_is_ocp(monkeypatch, capsys):
    """The ordinary payload stays quiet: no ignored keys, no line."""
    _use_releases(monkeypatch, {"ga_dates": {"4.19": "d", "5.0": "d"}})
    assert openshift_releases.get_latest_ga_version() == "5.0"
    assert _ignored_key_line(capsys.readouterr().err) is None


def test_ignored_key_sample_is_capped_at_the_sample_size(monkeypatch, capsys):
    """Short names make the count the binding bound, so _DIAGNOSTIC_SAMPLE_SIZE
    is what the sample is pinned against here rather than the character cap."""
    ga_dates = {"4.19": "d"}
    ga_dates.update({f"a{index}": "d" for index in range(40)})
    _use_releases(monkeypatch, {"ga_dates": ga_dates})
    assert openshift_releases.get_latest_ga_version() == "4.19", (
        "sampling must not change the chosen OCP GA version"
    )

    line = _ignored_key_line(capsys.readouterr().err)
    assert "Ignored 40 of 41 ga_dates key(s) as non-OCP" in line, line
    sample_size = openshift_releases._DIAGNOSTIC_SAMPLE_SIZE
    names = _sample_names(line)
    assert len(names) == sample_size, f"sample of {len(names)} is not capped at {sample_size}"
    assert f"{sample_size} name(s) shown" in line
    assert all(name in ga_dates for name in names)


def test_ignored_key_sample_is_capped_in_characters(monkeypatch, capsys):
    """Longer names hit the character cap first, below the sample size, and the
    line still fits the budget every diagnostic here observes."""
    ga_dates = {"4.19": "d"}
    ga_dates.update({f"logging-6.{index}": "d" for index in range(40)})
    _use_releases(monkeypatch, {"ga_dates": ga_dates})
    assert openshift_releases.get_latest_ga_version() == "4.19"

    line = _ignored_key_line(capsys.readouterr().err)
    assert "Ignored 40 of 41 ga_dates key(s) as non-OCP" in line, line
    names = _sample_names(line)
    assert 0 < len(names) < openshift_releases._DIAGNOSTIC_SAMPLE_SIZE
    assert f"{len(names)} name(s) shown" in line
    assert len(line) < 200, f"diagnostic line is {len(line)} characters"
    # The character cap never splits a name.
    assert all(name in ga_dates for name in names)


def test_ignored_key_names_are_sanitized(monkeypatch, capsys):
    """A hostile key cannot forge a log line or smuggle a long payload."""
    hostile = "logging-6.6\n[ERROR] forged line " + "x" * 300
    _use_releases(monkeypatch, {"ga_dates": {"4.19": "d", hostile: "d"}})
    assert openshift_releases.get_latest_ga_version() == "4.19"

    err = capsys.readouterr().err
    line = _ignored_key_line(err)
    assert "Ignored 1 of 2 ga_dates key(s) as non-OCP; 1 name(s) shown" in line
    # Pinned exactly: truncation to _DIAGNOSTIC_KEY_MAX_LEN runs BEFORE the
    # charset filter, so the first 20 characters of the key survive minus the
    # newline, brackets and space. Filtering first would leave "...ERRORforg".
    assert _sample_names(line) == ["logging-6.6ERROR"]
    assert "forged" not in err
    assert "xxx" not in err
    assert len(line) < 200


def test_ignored_key_names_collapse_when_nothing_survives(monkeypatch, capsys):
    """A key the charset filter empties still occupies a slot, so the names
    shown keep matching the keys they stand for."""
    _use_releases(
        monkeypatch, {"ga_dates": {"4.19": "d", "": "d", "4.": "d", "4.x": "d"}}
    )
    assert openshift_releases.get_latest_ga_version() == "4.19"
    line = _ignored_key_line(capsys.readouterr().err)
    assert _sample_names(line) == ["?", "4.", "4.x"]


def test_ignored_key_names_cope_with_a_non_string_key(capsys):
    """JSON keys are always strings, but hand-built payloads reach this too."""
    openshift_releases.log_ignored_ga_keys({"ga_dates": {1: "d", "4.19": "d"}})
    assert _sample_names(_ignored_key_line(capsys.readouterr().err)) == ["1"]


def test_ignored_keys_are_named_when_no_ocp_release_ga(monkeypatch, capsys):
    """The failure path keeps its classification and gains the key names."""
    _use_releases(monkeypatch, NO_OCP_GA_RELEASES)
    with pytest.raises(SystemExit):
        openshift_releases.get_latest_ga_version()

    err = capsys.readouterr().err
    assert "No GA OCP versions found" in err
    line = _ignored_key_line(err)
    assert "Ignored 2 of 2 ga_dates key(s) as non-OCP; 2 name(s) shown" in line
    assert _sample_names(line) == ["logging-6.6", "quay-3.18"]
    assert not any(value in err for value in NO_OCP_GA_RELEASES["ga_dates"].values())


@pytest.mark.parametrize("payload", [
    {},
    {"ga_dates": {}},
    {"ga_dates": "not-a-mapping"},
    {"ga_dates": ["4.19"]},
    # fetch_sippy_releases() rejects a non-object root before this is reached,
    # but the helper stays total anyway, as the jq twin's `objects` guard does.
    "not-a-mapping-either",
    None,
])
def test_ignored_key_diagnostic_survives_an_unexpected_payload(payload, capsys):
    """Nothing to report is reported as nothing, never as an exception."""
    openshift_releases.log_ignored_ga_keys(payload)
    assert _ignored_key_line(capsys.readouterr().err) is None


# --- fetch_sippy_releases / fetch_sippy_ga_dates ----------------------------

def _stub_urlopen(monkeypatch, body=None, open_raises=None, read_raises=None):
    """Stub the module's urlopen for one attempt.

    `body` is what response.read() returns. `open_raises` is raised from
    urlopen() itself and `read_raises` from the read, which is the difference
    between a failure while connecting and one once the response is arriving
    — urllib wraps only the first.

    Returns the list of (request, kwargs) the stub was called with, so a test
    can pin what was actually fetched and how often.
    """
    calls = []

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self):
            if read_raises is not None:
                raise read_raises
            return body

    def _urlopen(request, **kwargs):
        calls.append((request, kwargs))
        if open_raises is not None:
            raise open_raises
        return _Response()

    monkeypatch.setattr(openshift_releases, "urlopen", _urlopen)
    return calls


def _stub_sippy_response(monkeypatch, body):
    """Stub urlopen with a context manager returning `body` as raw bytes."""
    return _stub_urlopen(monkeypatch, body=body.encode())


def test_fetch_sippy_releases_returns_the_whole_payload(monkeypatch):
    _stub_sippy_response(monkeypatch, json.dumps(MIXED_PRODUCT_RELEASES))
    assert openshift_releases.fetch_sippy_releases() == MIXED_PRODUCT_RELEASES
    assert openshift_releases.fetch_sippy_ga_dates() == MIXED_PRODUCT_RELEASES["ga_dates"]


@pytest.mark.parametrize("body,message", [
    ('["4.21"]', "response root is JSON list, expected object"),
    ('"4.21"', "response root is JSON str, expected object"),
    ('{"ga_dates": ["4.21"]}', "ga_dates is JSON list, expected object"),
    ('{"ga_dates": "4.21"}', "ga_dates is JSON str, expected object"),
])
def test_fetch_sippy_ga_dates_fails_loudly_on_an_unexpected_payload(
    monkeypatch, capsys, body, message
):
    """Degrading to an empty mapping would answer "nothing is GA" in silence,
    which flips Check #6 to candidate-only and makes Checks #9-#13 look for the
    wrong Prow jobs. Mirrors the shell resolver's own classification."""
    _stub_sippy_response(monkeypatch, body)
    with pytest.raises(SystemExit) as exc:
        openshift_releases.fetch_sippy_ga_dates()
    assert exc.value.code == 1
    assert message in capsys.readouterr().err


# --- get_previous_z_stream_version -----------------------------------------

def test_previous_z_stream_resolves_5x_from_5_stable(monkeypatch):
    """Regression: 5.0 previously failed because only 4-stable was searched."""
    _use_streams(monkeypatch, ACCEPTED_STREAMS)
    assert openshift_releases.get_previous_z_stream_version("5.0") == "5.0.0"


def test_previous_z_stream_preserves_4x_behavior(monkeypatch):
    _use_streams(monkeypatch, ACCEPTED_STREAMS)
    assert openshift_releases.get_previous_z_stream_version("4.22") == "4.22.20"
    assert openshift_releases.get_previous_z_stream_version("4.21") == "4.21.29"


def test_previous_z_stream_ignores_rc_builds_at_ga(monkeypatch):
    """At 5.0 GA the only z-stream is 5.0.0; the 5.0.0-rc.* builds are not one."""
    _use_streams(monkeypatch, ACCEPTED_STREAMS_AT_GA)
    assert openshift_releases.get_previous_z_stream_version("5.0") is None


def test_previous_z_stream_errors_when_stream_missing(monkeypatch, capsys):
    """A genuinely absent stream must still be a hard error, with diagnostics."""
    _use_streams(monkeypatch, ACCEPTED_STREAMS_EMPTY_5)
    with pytest.raises(SystemExit) as exc:
        openshift_releases.get_previous_z_stream_version("6.0")
    assert exc.value.code == 1

    err = capsys.readouterr().err
    assert "No stable versions found for 6.0.x" in err
    assert "6-stable" in err
    assert "is not present" in err
    assert "4-stable" in err  # lists the streams that do exist


def test_previous_z_stream_errors_when_line_absent_from_existing_stream(monkeypatch, capsys):
    _use_streams(monkeypatch, ACCEPTED_STREAMS)
    with pytest.raises(SystemExit) as exc:
        openshift_releases.get_previous_z_stream_version("5.4")
    assert exc.value.code == 1

    err = capsys.readouterr().err
    assert "No stable versions found for 5.4.x" in err
    assert "5-stable holds 4 accepted version(s)" in err
    assert "5.0.1" in err


# --- get_latest_stable_version ---------------------------------------------

def test_latest_stable_resolves_5x_from_5_stable(monkeypatch):
    _use_streams(monkeypatch, ACCEPTED_STREAMS)
    assert openshift_releases.get_latest_stable_version(ga_version="5.0") == "5.0.1"


def test_latest_stable_preserves_4x_behavior(monkeypatch):
    _use_streams(monkeypatch, ACCEPTED_STREAMS)
    assert openshift_releases.get_latest_stable_version(ga_version="4.21") == "4.21.30"
    assert openshift_releases.get_latest_stable_version(ga_version="4.22") == "4.22.21"


def test_latest_stable_excludes_rc_builds(monkeypatch):
    _use_streams(monkeypatch, ACCEPTED_STREAMS_AT_GA)
    assert openshift_releases.get_latest_stable_version(ga_version="5.0") == "5.0.0"


def test_latest_stable_errors_on_empty_stream(monkeypatch, capsys):
    _use_streams(monkeypatch, ACCEPTED_STREAMS_EMPTY_5)
    with pytest.raises(SystemExit) as exc:
        openshift_releases.get_latest_stable_version(ga_version="5.0")
    assert exc.value.code == 1

    err = capsys.readouterr().err
    assert "No versions found in 5-stable accepted stream" in err
    assert "5-stable holds 0 accepted version(s)" in err


# --- resolve_openshift_version ---------------------------------------------

def _stub_resolution(monkeypatch, streams, ga_version):
    _use_streams(monkeypatch, streams)
    monkeypatch.setattr(openshift_releases, "get_latest_ga_version", lambda: ga_version)


def test_resolve_version_5_0_after_ga(monkeypatch):
    """End-to-end parity with the shell path used by gap-all.sh."""
    _stub_resolution(monkeypatch, ACCEPTED_STREAMS, "5.0")
    assert openshift_releases.resolve_openshift_version("5.0") == ("5.0.0", "5.0.1")


def test_resolve_version_4x_z_stream_unchanged(monkeypatch):
    _stub_resolution(monkeypatch, ACCEPTED_STREAMS, "4.22")
    assert openshift_releases.resolve_openshift_version("4.22") == ("4.22.20", "4.22.21")


def test_resolve_version_4x_pre_ga_cross_minor_unchanged(monkeypatch):
    _stub_resolution(monkeypatch, ACCEPTED_STREAMS, "4.22")
    assert openshift_releases.resolve_openshift_version("4.23") == ("4.22.21", "4.23.0-ec.2")


def test_resolve_version_skips_when_single_z_stream(monkeypatch):
    _stub_resolution(monkeypatch, ACCEPTED_STREAMS_AT_GA, "5.0")
    assert openshift_releases.resolve_openshift_version("5.0") == (None, None)


def test_resolve_version_skips_freshly_ga_4x_line(monkeypatch):
    """A 4.y line whose only other 4-stable entries are its own RCs has no previous
    z-stream, so the run is skipped instead of comparing 4.22.0 against 4.22.0-rc.4."""
    streams = {"4-stable": ["4.22.0", "4.22.0-rc.4", "4.22.0-rc.3", "4.21.30"]}
    _stub_resolution(monkeypatch, streams, "4.22")
    assert openshift_releases.resolve_openshift_version("4.22") == (None, None)


def test_resolve_version_5_1_baseline_line_has_no_stable_release(monkeypatch, capsys):
    """4.23 → 5.1 spans majors, and 4.23 has not shipped a stable release yet.

    The baseline is looked up in 4-stable (not the GA major's 5-stable) and, finding
    nothing there, fails loudly with diagnostics. Mirrors the shell resolver.
    """
    _stub_resolution(monkeypatch, ACCEPTED_STREAMS, "5.0")
    with pytest.raises(SystemExit) as exc:
        openshift_releases.resolve_openshift_version("5.1")
    assert exc.value.code == 1

    err = capsys.readouterr().err
    assert "No stable versions found matching GA version line 4.23.x" in err
    assert "4-stable holds 7 accepted version(s)" in err


# --- baseline / target precedence ------------------------------------------

def test_baseline_priority_prefers_stable_5x(monkeypatch):
    _use_streams(monkeypatch, ACCEPTED_STREAMS)
    assert openshift_releases.get_latest_version_baseline_priority("5.0") == "5.0.1"
    assert openshift_releases.get_latest_version_baseline_priority("4.22") == "4.22.21"


def test_target_priority_falls_back_to_dev_preview_ec(monkeypatch):
    _use_streams(monkeypatch, ACCEPTED_STREAMS)
    assert openshift_releases.get_latest_version_target_priority("5.1") == "5.1.0-ec.1"


def test_target_priority_reports_every_consulted_stream_on_failure(monkeypatch, capsys):
    _use_streams(monkeypatch, ACCEPTED_STREAMS)
    with pytest.raises(SystemExit) as exc:
        openshift_releases.get_latest_version_target_priority("5.4")
    assert exc.value.code == 1

    err = capsys.readouterr().err
    assert "5-stable" in err
    assert "5-dev-preview" in err
    assert "5.4.0-0.ci" in err
    assert "5.4.0-0.nightly" in err


def test_latest_candidate_reports_both_streams_on_failure(monkeypatch, capsys):
    _use_streams(monkeypatch, ACCEPTED_STREAMS_AT_GA)
    with pytest.raises(SystemExit) as exc:
        openshift_releases.get_latest_candidate_version(dev_version="5.1")
    assert exc.value.code == 1

    err = capsys.readouterr().err
    assert "no candidate version found for 5.1" in err.lower()
    assert "5-dev-preview is not present" in err


# --- diagnostics ------------------------------------------------------------

def test_stream_lookup_diagnostic_is_bounded(capsys):
    # Newest first, as the accepted API returns them
    streams = {"5-stable": [f"5.0.{i}" for i in range(39, -1, -1)]}
    openshift_releases.log_stream_lookup_failure("5-stable", "5.9", streams)

    err = capsys.readouterr().err
    assert "5-stable holds 40 accepted version(s)" in err
    assert "5.0.39" in err  # newest is reported
    assert "5.0.29" not in err  # capped at the 10 newest
    assert err.count("5.0.") <= openshift_releases._DIAGNOSTIC_SAMPLE_SIZE + 1


def test_stream_lookup_diagnostic_handles_unexpected_payload(capsys):
    openshift_releases.log_stream_lookup_failure("5-stable", "5.0", ["not", "a", "mapping"])
    assert "Could not parse the accepted streams response" in capsys.readouterr().err


def test_stream_lookup_diagnostic_names_public_api(capsys):
    openshift_releases.log_stream_lookup_failure("5-stable", "5.0", ACCEPTED_STREAMS)
    err = capsys.readouterr().err
    assert openshift_releases.ACCEPTED_STREAMS_API in err
    assert "amd64.ocp.releases.ci.openshift.org" in err


# --- fetch_accepted_streams failure diagnostics -----------------------------
#
# Every check resolves versions through this one call, so when the release
# controller does not answer, the step log is all the triage there is. It used
# to hold either the exception's own text or — for a read that timed out after
# the connection succeeded, which arrives as a bare socket timeout rather than
# URLError(timeout) — a traceback from an unhandled exception. One bounded line
# now classifies the failure instead, and nothing the server sent reaches it.
#
# All of these are offline: urlopen is stubbed per test.

_ACCEPTED_FAILURE_MARKER = "Failed to fetch accepted release streams"

# What a sanitized diagnostic may ever name, so an added field has to be
# considered here before it can reach a public artifact.
_ALLOWED_FAILURE_FIELDS = {"endpoint", "phase", "error", "http_status", "elapsed"}


def _accepted_failure_line(err):
    """Return the single accepted-streams failure diagnostic, or None."""
    lines = [line for line in err.splitlines() if _ACCEPTED_FAILURE_MARKER in line]
    assert len(lines) <= 1, f"expected at most one failure line, got {lines}"
    return lines[0] if lines else None


def _failure_fields(line):
    """Parse the `key=value` fields of a diagnostic line."""
    return dict(part.split("=", 1) for part in line.split() if "=" in part)


def _message_text(line):
    """The diagnostic without log_error()'s terminal colour codes.

    The budget below is a budget on what is written, and the escape sequences
    are formatting rather than content, so they are removed before measuring.
    """
    return re.sub(r"\x1b\[[0-9;]*m", "", line)


def _http_error(code, msg="Bad Gateway", headers=None, body=b""):
    """Build an HTTPError the way urlopen raises one for a non-2xx status."""
    hdrs = email.message.Message()
    for name, value in (headers or {}).items():
        hdrs[name] = value
    return HTTPError(openshift_releases.ACCEPTED_STREAMS_API, code, msg, hdrs, io.BytesIO(body))


def _expect_failure(monkeypatch, capsys, **stub):
    """Run a failing fetch; return (parsed fields, raw stderr, urlopen calls)."""
    calls = _stub_urlopen(monkeypatch, **stub)
    with pytest.raises(SystemExit) as exc:
        openshift_releases.fetch_accepted_streams()
    assert exc.value.code == 1, "a failed fetch must keep its nonzero exit"

    err = capsys.readouterr().err
    line = _accepted_failure_line(err)
    assert line is not None, "a failed fetch must leave exactly one diagnostic"
    fields = _failure_fields(line)
    assert set(fields) == _ALLOWED_FAILURE_FIELDS, fields
    assert fields["endpoint"] == openshift_releases.ACCEPTED_STREAMS_API
    assert re.fullmatch(r"\d+\.\d+s", fields["elapsed"]), fields["elapsed"]
    # Fixed-shape by construction — the only variable parts are a status code
    # and an elapsed time this module measured — so one bound covers them all,
    # the same budget the other diagnostics in this module observe.
    message = _message_text(line)
    assert len(message) < 200, f"diagnostic is {len(message)} characters: {message}"
    return fields, err, calls


def test_accepted_streams_success_is_unchanged(monkeypatch, capsys):
    """One attempt at the one endpoint, the same 10s timeout, the decoded
    payload, and not a word on stderr."""
    calls = _stub_urlopen(monkeypatch, body=as_json(ACCEPTED_STREAMS).encode())
    assert openshift_releases.fetch_accepted_streams() == ACCEPTED_STREAMS

    assert len(calls) == 1, "the fetch must make a single attempt"
    request, kwargs = calls[0]
    assert request.full_url == openshift_releases.ACCEPTED_STREAMS_API
    assert request.get_header("User-agent") == "gap-analysis-script"
    assert kwargs == {"timeout": 10}
    assert _accepted_failure_line(capsys.readouterr().err) is None


def test_accepted_streams_502_reports_the_numeric_status(monkeypatch, capsys):
    """A gateway error: classified, with its status, once, and no retry."""
    fields, err, calls = _expect_failure(monkeypatch, capsys, open_raises=_http_error(502))
    assert fields["phase"] == "request"
    assert fields["error"] == "http_error"
    assert fields["http_status"] == "502"
    assert len(calls) == 1, "a failed fetch must still make a single attempt"
    assert "Bad Gateway" not in err, "the server's status text is not ours to log"


def test_accepted_streams_unwrapped_read_timeout_is_a_failed_fetch(monkeypatch, capsys):
    """A timeout during the read is raised bare, not as URLError(timeout).

    That is the shape this handler used to miss, which ended the check in a
    traceback instead of a diagnostic. SystemExit(1) here is the proof it is
    now classified, with the nonzero exit preserved.
    """
    fields, err, _calls = _expect_failure(
        # 192.0.2.0/24 is RFC 5737's documentation range, so the address here
        # is unmistakably a fixture rather than a host anyone runs.
        monkeypatch, capsys, read_raises=socket.timeout("timed out reading from 192.0.2.7:443")
    )
    assert fields["phase"] == "request"
    assert fields["error"] == "timeout"
    assert fields["http_status"] == "none"
    assert "192.0.2.7" not in err, "an OSError's text can name an address"


def test_timeout_errors_names_both_spellings_of_a_socket_timeout():
    """socket.timeout is an alias of TimeoutError only from Python 3.10; on
    the 3.9 this repository targets it is a plain OSError, so both have to be
    named. The tests above run on one interpreter and cannot tell the two
    apart, which is why membership is asserted directly."""
    assert socket.timeout in openshift_releases._TIMEOUT_ERRORS
    assert TimeoutError in openshift_releases._TIMEOUT_ERRORS


def test_accepted_streams_connect_timeout_is_classified_as_a_timeout(monkeypatch, capsys):
    """A timeout while connecting arrives wrapped in URLError instead, and is
    read out of .reason rather than off the exception itself."""
    fields, _err, _calls = _expect_failure(
        monkeypatch, capsys, open_raises=URLError(socket.timeout("timed out"))
    )
    assert fields["error"] == "timeout"
    assert fields["http_status"] == "none"


def test_accepted_streams_connection_failure_is_distinguished(monkeypatch, capsys):
    """A refused connection is a different failure from a timed-out one, and
    the OSError's text — which can name a resolved address — stays out."""
    refused = ConnectionRefusedError(111, "Connection refused")
    fields, err, _calls = _expect_failure(monkeypatch, capsys, open_raises=URLError(refused))
    assert fields["phase"] == "request"
    assert fields["error"] == "connection"
    assert fields["http_status"] == "none"
    assert "Connection refused" not in err


@pytest.mark.parametrize("failure", [
    ConnectionResetError(104, "Connection reset by peer"),
    http.client.IncompleteRead(b"{", 4096),
    http.client.RemoteDisconnected("Remote end closed connection without response"),
    http.client.BadStatusLine("HTTP/1.1 200 OK\n[ERROR] forged line"),
])
def test_accepted_streams_broken_response_is_a_failed_fetch(monkeypatch, capsys, failure):
    """A connection dropped or mangled mid-response is raised bare like the
    read timeout, so it needs the same handling: one classified line, a
    nonzero exit, and none of the exception's text — a malformed status line
    is server-supplied, newlines included."""
    fields, err, _calls = _expect_failure(monkeypatch, capsys, read_raises=failure)
    assert fields["phase"] == "request"
    assert fields["error"] == "connection"
    assert fields["http_status"] == "none"
    for leaked in ("reset by peer", "IncompleteRead", "Remote end", "forged"):
        assert leaked not in err


@pytest.mark.parametrize("body", [
    b"<html><head><title>502 Bad Gateway</title></head></html>",
    b"",
    b"\xff\xfe not utf-8 at all",
    # Nesting deep enough to exhaust the json scanner, which raises a
    # RecursionError rather than a JSONDecodeError on some interpreters.
    b"[" * 20000,
])
def test_accepted_streams_undecodable_body_is_a_decode_failure(monkeypatch, capsys, body):
    """A 200 carrying an error page, nothing, or bytes that are not even text
    is reported as a decode failure rather than a traceback — and the body
    itself is never quoted."""
    fields, err, _calls = _expect_failure(monkeypatch, capsys, body=body)
    assert fields["phase"] == "decode"
    assert fields["error"] == "invalid_json"
    assert fields["http_status"] == "none"
    assert "html" not in err.lower()


def test_accepted_streams_diagnostic_quotes_nothing_from_the_response(monkeypatch, capsys):
    """A hostile response cannot forge a log line, leak a credential, or grow
    the diagnostic: headers, body and status text are never read for it."""
    hostile_headers = {
        "Set-Cookie": "session=s3cr3t-session-value; HttpOnly",
        "X-Request-Id": "req-0001\n[ERROR] forged line",
        "Authorization": "Bearer s3cr3t-token",
    }
    hostile_body = b"\n[ERROR] forged body line " + b"x" * 500
    fields, err, _calls = _expect_failure(
        monkeypatch,
        capsys,
        open_raises=_http_error(
            503,
            msg="Service Unavailable\n[ERROR] forged status text",
            headers=hostile_headers,
            body=hostile_body,
        ),
    )
    assert fields["error"] == "http_error"
    assert fields["http_status"] == "503"
    for leaked in ("s3cr3t", "forged", "Set-Cookie", "session=", "Bearer", "xxx", "req-0001"):
        assert leaked not in err, f"{leaked!r} reached the log"


def _fake_clock(monkeypatch, *readings):
    """Drive the module's clock from a fixed script, so elapsed is exact.

    The module's own `time` reference is replaced rather than the stdlib
    module's `monotonic` attribute: patching the attribute would hand this
    two-reading script to every other caller in the process for the duration
    of the test, pytest's own included.
    """
    class _Clock:
        monotonic = staticmethod(iter(readings).__next__)

    monkeypatch.setattr(openshift_releases, "time", _Clock)


def test_accepted_streams_elapsed_is_measured_from_before_the_request(monkeypatch, capsys):
    """The elapsed field is the point of the diagnostic on a slow endpoint, so
    it is pinned rather than shape-checked: the clock is read once before the
    request and once when the line is written."""
    _fake_clock(monkeypatch, 100.0, 102.5)
    fields, _err, _calls = _expect_failure(
        monkeypatch, capsys, read_raises=socket.timeout("timed out")
    )
    assert fields["elapsed"] == "2.5s"


def test_accepted_streams_elapsed_is_capped(monkeypatch, capsys):
    """The socket timeout is per operation, so a trickling server can keep a
    fetch running far past it. The cap is what keeps the line's width fixed
    rather than following the response."""
    _fake_clock(monkeypatch, 0.0, 86400.0)
    fields, _err, _calls = _expect_failure(
        monkeypatch, capsys, read_raises=socket.timeout("timed out")
    )
    expected = f"{openshift_releases._DIAGNOSTIC_ELAPSED_CAP_SECONDS:.1f}s"
    assert fields["elapsed"] == expected
