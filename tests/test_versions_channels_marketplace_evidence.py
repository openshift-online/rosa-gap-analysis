"""CHECK #6 marketplace-lookup provenance: offline, deterministic, no CLI calls.

Every test stubs subprocess.run, so nothing here contacts OCM, ROSA or any cloud
API. The assertions cover what the marketplace artifacts must now distinguish —
a matched record, a successful lookup with no matching record, an explicit
disabled flag, an empty upstream response and a failed lookup — plus the rules
that must not move: the number of CLI calls, the enablement flags the gate reads,
the exit code, and the ban on raw CLI output in the evidence.
"""

import json
import re
import subprocess
import sys
from unittest.mock import patch

import pytest

from tests.conftest import gap_versions_channels as gvc


class FakeCompleted:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _version_record(version, rosa_enabled=True, gcp_enabled=True):
    """One OCM /versions item, shaped like the fields the check reads."""
    return {
        'id': f'openshift-v{version}',
        'raw_id': version,
        'rosa_enabled': rosa_enabled,
        'gcp_marketplace_enabled': gcp_enabled,
        'hosted_control_plane_enabled': True,
        'enabled': True,
    }


def _ocm_payload(records):
    return FakeCompleted(stdout=json.dumps({'items': records}))


SEARCH_RE = re.compile(r"^search=raw_id like '([0-9.]+)%' and channel_group='([a-z]+)'$")


class CliStub:
    """subprocess.run stub that records every invocation it answers.

    ``ocm_versions`` is either one response for every lookup, or a
    ``{(minor, channel_group): response}`` table so a single run can mix
    successes and failures across channels.
    """

    def __init__(self, ocm_versions, authenticated=True, rosa_stdout="VERSION\n"):
        self.ocm_versions = ocm_versions
        self.authenticated = authenticated
        self.rosa_stdout = rosa_stdout
        self.calls = []

    def _ocm_response(self, cmd):
        if not isinstance(self.ocm_versions, dict):
            return self.ocm_versions
        searches = [SEARCH_RE.match(arg) for arg in cmd if arg.startswith('search=')]
        assert len(searches) == 1 and searches[0], f"unparsable search in {cmd}"
        return self.ocm_versions[searches[0].groups()]

    def __call__(self, cmd, *args, **kwargs):
        self.calls.append(list(cmd))
        if cmd[:2] == ['ocm', 'whoami']:
            return FakeCompleted(returncode=0 if self.authenticated else 1)
        if cmd[0] == 'ocm':
            response = self._ocm_response(cmd)
            if isinstance(response, Exception):
                raise response
            return response
        if cmd[0] == 'rosa':
            return FakeCompleted(stdout=self.rosa_stdout)
        raise AssertionError(f"unexpected command: {cmd}")

    @property
    def ocm_version_calls(self):
        return [c for c in self.calls if c[:2] == ['ocm', 'get']]


def _analyze(stub, **kwargs):
    params = {
        'baseline_minor': '4.21',
        'target_minor': '4.22',
        'baseline_full': '4.21.1',
        'target_full': '4.22.1',
        'baseline_channels': ['stable'],
        'target_channels': ['stable'],
    }
    params.update(kwargs)
    with patch.object(gvc.subprocess, 'run', side_effect=stub):
        return gvc.analyze_marketplace_availability(**params)


def test_matched_record_reports_the_explicit_enabled_flag():
    stub = CliStub(_ocm_payload([_version_record('4.22.1'), _version_record('4.21.1')]))
    result = _analyze(stub)

    assert result['aws']['target']['rosa_enabled'] is True
    assert result['gcp']['target']['gcp_marketplace_enabled'] is True
    assert result['ocm_query_evidence']['ocm_authenticated'] is True
    assert result['ocm_query_evidence']['lookup_status'] == gvc.MKT_ATTEMPTED
    resolution = result['ocm_query_evidence']['record_resolution']
    assert resolution['aws']['target'] == gvc.MKT_ENABLED
    assert resolution['gcp']['target'] == gvc.MKT_ENABLED
    assert resolution['aws']['baseline'] == gvc.MKT_ENABLED
    summary = result['ocm_query_evidence']['summary']
    assert summary['queries'] == 2
    assert summary[gvc.OUTCOME_OK_NONEMPTY] == 2
    assert summary['errors'] == 0
    # No minor fallback was needed, so only two version lookups ran.
    assert len(stub.ocm_version_calls) == 2


def test_disabled_flag_is_distinct_from_a_missing_record():
    stub = CliStub(_ocm_payload([
        _version_record('4.22.1', rosa_enabled=False, gcp_enabled=False),
        _version_record('4.21.1', rosa_enabled=False, gcp_enabled=False),
    ]))
    result = _analyze(stub)

    assert result['aws']['target']['rosa_enabled'] is False
    resolution = result['ocm_query_evidence']['record_resolution']
    assert resolution['aws']['target'] == gvc.MKT_DISABLED
    assert resolution['gcp']['target'] == gvc.MKT_DISABLED
    assert result['ocm_query_evidence']['summary']['errors'] == 0


def test_successful_lookup_without_a_matching_record():
    """Upstream answered with versions; none of them is the version we asked about."""
    stub = CliStub(_ocm_payload([_version_record('4.22.9', rosa_enabled=False),
                                 _version_record('4.21.9', rosa_enabled=False)]))
    result = _analyze(stub)

    assert result['aws']['target']['rosa_enabled'] is None
    resolution = result['ocm_query_evidence']['record_resolution']
    assert resolution['aws']['target'] == gvc.MKT_RECORD_NOT_FOUND
    assert resolution['aws']['baseline'] == gvc.MKT_RECORD_NOT_FOUND
    assert resolution['gcp']['target'] == gvc.MKT_RECORD_NOT_FOUND
    summary = result['ocm_query_evidence']['summary']
    assert summary[gvc.OUTCOME_OK_NONEMPTY] == summary['queries'] == 3
    assert summary['errors'] == 0


def test_empty_upstream_response_is_distinguished_from_filtering():
    stub = CliStub(_ocm_payload([]))
    result = _analyze(stub)

    summary = result['ocm_query_evidence']['summary']
    assert summary[gvc.OUTCOME_OK_EMPTY_UPSTREAM] == summary['queries'] == 3
    assert summary[gvc.OUTCOME_OK_NONEMPTY] == 0
    assert summary['errors'] == 0
    resolution = result['ocm_query_evidence']['record_resolution']
    assert resolution['aws']['target'] == gvc.MKT_RECORD_NOT_FOUND


def test_failed_lookup_is_not_reported_as_a_successful_absence():
    """The ambiguity this evidence exists to resolve: absent versus never answered."""
    failed = CliStub(FakeCompleted(returncode=1, stderr='not logged in'))
    absent = CliStub(_ocm_payload([]))
    failed_result = _analyze(failed)
    absent_result = _analyze(absent)

    # Identical report flags...
    assert (failed_result['aws']['target']['rosa_enabled']
            is absent_result['aws']['target']['rosa_enabled'] is None)
    # ...now carry different, explicit provenance.
    failed_resolution = failed_result['ocm_query_evidence']['record_resolution']
    absent_resolution = absent_result['ocm_query_evidence']['record_resolution']
    assert failed_resolution['aws']['target'] == gvc.MKT_LOOKUP_FAILED
    assert failed_resolution['gcp']['baseline'] == gvc.MKT_LOOKUP_FAILED
    assert absent_resolution['aws']['target'] == gvc.MKT_RECORD_NOT_FOUND
    failed_summary = failed_result['ocm_query_evidence']['summary']
    assert failed_summary['errors'] == failed_summary['queries'] == 3
    assert failed_summary['error_kinds'] == {'exit_code': 3}


@pytest.mark.parametrize('response, expected_kind', [
    (subprocess.TimeoutExpired(cmd=['ocm'], timeout=30), 'timeout'),
    (FakeCompleted(stdout='<html>502 Bad Gateway</html>'), 'invalid_json'),
    (FileNotFoundError('ocm'), 'cli_not_found'),
    (FakeCompleted(returncode=2, stderr='boom'), 'exit_code'),
])
def test_lookup_error_categories_are_recorded(response, expected_kind):
    stub = CliStub(response)
    result = _analyze(stub)

    evidence = result['ocm_query_evidence']
    assert {a['error_kind'] for a in evidence['attempts']} == {expected_kind}
    assert evidence['summary']['error_kinds'] == {expected_kind: 3}
    assert evidence['record_resolution']['aws']['target'] == gvc.MKT_LOOKUP_FAILED
    assert 'html' not in json.dumps(evidence).lower()


def test_unauthenticated_ocm_records_skipped_not_attempted():
    stub = CliStub(_ocm_payload([_version_record('4.22.1')]), authenticated=False)
    result = _analyze(stub)

    assert result['available'] is False
    evidence = result['ocm_query_evidence']
    assert evidence['ocm_authenticated'] is False
    assert evidence['lookup_status'] == gvc.MKT_SKIPPED
    assert evidence['attempts'] == []
    assert evidence['summary']['queries'] == 0
    for category in ('aws', 'gcp'):
        for role in ('baseline', 'target'):
            assert evidence['record_resolution'][category][role] == gvc.MKT_SKIPPED
    # The gate was never opened, so no version lookup may have run.
    assert stub.ocm_version_calls == []


def test_one_failed_channel_marks_the_whole_role_as_lookup_failed():
    """A later empty channel must not overwrite an earlier channel's failure."""
    responses = {('4.21', channel): _ocm_payload([_version_record('4.21.1')])
                 for channel in gvc.GA_CHANNELS}
    responses.update({('4.22', channel): _ocm_payload([]) for channel in gvc.GA_CHANNELS})
    responses[('4.22', gvc.GA_CHANNELS[0])] = FakeCompleted(returncode=1, stderr='boom')
    stub = CliStub(responses)
    result = _analyze(stub,
                      baseline_channels=gvc.GA_CHANNELS,
                      target_channels=gvc.GA_CHANNELS)

    resolution = result['ocm_query_evidence']['record_resolution']
    assert resolution['aws']['target'] == gvc.MKT_LOOKUP_FAILED
    assert resolution['gcp']['target'] == gvc.MKT_LOOKUP_FAILED
    # The baseline's own lookups all succeeded, so it keeps its explicit flag.
    assert resolution['aws']['baseline'] == gvc.MKT_ENABLED
    assert result['ocm_query_evidence']['summary']['error_kinds'] == {'exit_code': 1}


@pytest.mark.parametrize('skip_baseline, skip_target', [(False, True), (True, False), (True, True)])
def test_gcp_skip_is_recorded_per_version(skip_baseline, skip_target):
    stub = CliStub(_ocm_payload([_version_record('4.22.1'), _version_record('4.21.1')]))
    result = _analyze(stub, skip_gcp_baseline=skip_baseline, skip_gcp_target=skip_target)

    resolution = result['ocm_query_evidence']['record_resolution']
    assert resolution['gcp']['target'] == (gvc.MKT_SKIPPED if skip_target else gvc.MKT_ENABLED)
    assert resolution['gcp']['baseline'] == (gvc.MKT_SKIPPED if skip_baseline else gvc.MKT_ENABLED)
    # ROSA Classic is never skipped for a 5.x version, only OSD GCP is.
    assert resolution['aws']['target'] == gvc.MKT_ENABLED


def test_baseline_minor_fallback_is_labelled():
    stub = CliStub(_ocm_payload([_version_record('4.21.9'), _version_record('4.22.9')]))
    result = _analyze(stub, baseline_full='4.21.1')

    assert result['aws']['baseline']['rosa_enabled'] is True
    assert result['gcp']['baseline']['gcp_marketplace_enabled'] is True
    resolution = result['ocm_query_evidence']['record_resolution']
    assert resolution['aws']['baseline'] == gvc.MKT_ENABLED_MINOR_FALLBACK
    assert resolution['gcp']['baseline'] == gvc.MKT_ENABLED_MINOR_FALLBACK
    assert {a['role'] for a in result['ocm_query_evidence']['attempts']} == {
        'target', 'baseline', 'baseline_minor_fallback'}


def test_minor_fallback_leaves_gcp_unresolved_when_only_rosa_matches():
    """The fallback scans for rosa_enabled only, so GCP can stay unresolved."""
    stub = CliStub(_ocm_payload([_version_record('4.21.9', gcp_enabled=False)]))
    result = _analyze(stub, baseline_full='4.21.1')

    assert result['gcp']['baseline']['gcp_marketplace_enabled'] is None
    resolution = result['ocm_query_evidence']['record_resolution']
    assert resolution['aws']['baseline'] == gvc.MKT_ENABLED_MINOR_FALLBACK
    assert resolution['gcp']['baseline'] == gvc.MKT_RECORD_NOT_FOUND


def test_matched_baseline_stops_querying_further_channels():
    """The early exit after a baseline match is preserved: one lookup, not four."""
    stub = CliStub(_ocm_payload([_version_record('4.21.1'), _version_record('4.22.1')]))
    _analyze(stub, baseline_channels=gvc.GA_CHANNELS, target_channels=['stable'])

    # 1 target channel + 1 baseline channel (matched in the first, no fallback).
    assert len(stub.ocm_version_calls) == 2


def test_cli_call_count_is_unchanged_for_the_ga_channel_set():
    """Four GA channels, no match anywhere: target 4 + baseline 4 + fallback 4."""
    stub = CliStub(_ocm_payload([_version_record('4.22.9', rosa_enabled=False)]))
    result = _analyze(stub,
                      baseline_channels=gvc.GA_CHANNELS,
                      target_channels=gvc.GA_CHANNELS)

    assert len(stub.ocm_version_calls) == 12
    assert result['ocm_query_evidence']['summary']['queries'] == 12
    # One `ocm whoami` gate call, exactly as before.
    assert len([c for c in stub.calls if c[:2] == ['ocm', 'whoami']]) == 1


def test_lookup_parameters_and_timeout_are_unchanged():
    stub = CliStub(_ocm_payload([]))
    _analyze(stub)

    call = stub.ocm_version_calls[0]
    assert call == ['ocm', 'get', '/api/clusters_mgmt/v1/versions',
                    '--parameter', "search=raw_id like '4.22%' and channel_group='stable'",
                    '--parameter', 'size=100',
                    '--parameter', 'order=raw_id desc']
    with patch.object(gvc.subprocess, 'run', side_effect=stub) as run:
        gvc.fetch_ocm_versions('4.22', 'stable')
    assert run.call_args.kwargs['timeout'] == 30


def test_invalid_lookup_input_is_recorded_without_querying():
    with patch.object(gvc.subprocess, 'run', side_effect=AssertionError('must not run')):
        items, attempt = gvc.fetch_ocm_versions_with_evidence('4.22.1', 'stable')
        _items, channel_attempt = gvc.fetch_ocm_versions_with_evidence('4.22', 'Stable; rm -rf /')

    assert items == []
    assert attempt['source'] == 'input'
    assert attempt['error_kind'] == 'invalid_minor_version'
    assert channel_attempt['error_kind'] == 'invalid_channel_group'
    assert 'rm -rf' not in json.dumps(channel_attempt)


def test_legacy_list_returning_caller_contract_is_preserved():
    stub = CliStub(_ocm_payload([_version_record('4.22.1')]))
    with patch.object(gvc.subprocess, 'run', side_effect=stub):
        items = gvc.fetch_ocm_versions('4.22', 'stable')

    assert [item['raw_id'] for item in items] == ['4.22.1']


def test_marketplace_evidence_excludes_raw_cli_output_and_secrets():
    secret_stderr = "Bearer sk-live-SUPERSECRET on https://user:pw@sso.example/token"
    stub = CliStub(FakeCompleted(returncode=1, stderr=secret_stderr))
    result = _analyze(stub)

    evidence = result['ocm_query_evidence']
    serialized = json.dumps(evidence)
    for marker in ('sk-live-SUPERSECRET', 'Bearer', 'user:pw', 'sso.example'):
        assert marker not in serialized
    allowed_attempt_keys = {
        'source', 'role', 'query', 'status', 'error_kind', 'upstream_item_count',
        'matched_count', 'filtered_out_count', 'filtered_out_sample',
        'filtered_out_unparsable_count',
    }
    for attempt in evidence['attempts']:
        assert set(attempt) == allowed_attempt_keys
        assert set(attempt['query']) <= {
            'command', 'endpoint', 'search', 'size', 'order', 'channel_group', 'check',
        }


def test_attempt_list_is_bounded_but_counters_are_complete():
    evidence = gvc._new_marketplace_evidence()
    for _ in range(gvc.MARKETPLACE_ATTEMPT_LIMIT + 5):
        attempt = gvc._new_marketplace_attempt('ocm', 'target', {'command': 'ocm get'})
        gvc._record_marketplace_attempt(evidence, gvc._mark_attempt_error(attempt, 'exit_code'))

    assert len(evidence['attempts']) == gvc.MARKETPLACE_ATTEMPT_LIMIT
    assert evidence['attempts_omitted'] == 5
    assert evidence['summary']['queries'] == gvc.MARKETPLACE_ATTEMPT_LIMIT + 5


def test_summary_invariant_holds():
    stub = CliStub(_ocm_payload([_version_record('4.22.9')]))
    summary = _analyze(stub)['ocm_query_evidence']['summary']

    assert (summary[gvc.OUTCOME_OK_NONEMPTY] + summary[gvc.OUTCOME_OK_EMPTY_UPSTREAM]
            + summary['errors']) == summary['queries']


def test_report_summary_view_drops_the_attempt_list():
    stub = CliStub(_ocm_payload([_version_record('4.22.1')]))
    result = _analyze(stub)

    view = gvc.summarize_marketplace_ocm_evidence(result)
    assert 'attempts' not in view
    assert view['record_resolution'] == result['ocm_query_evidence']['record_resolution']
    assert view['summary'] == result['ocm_query_evidence']['summary']
    # A report without marketplace evidence (older run) summarizes to nothing.
    assert gvc.summarize_marketplace_ocm_evidence({}) == {}
    assert gvc.summarize_marketplace_ocm_evidence(None) == {}


# --- Artifact consumer path: run the check end to end, offline -----------------

def _run_main(tmp_path, monkeypatch, stub, target_is_ga=True):
    """Run main() with every network/CLI dependency stubbed; return (exit_code, report)."""
    monkeypatch.setattr(sys, 'argv',
                        ['gap-versions-channels.py', '--baseline', '4.21.1', '--target', '4.22.1',
                         '--report-dir', str(tmp_path)])
    monkeypatch.setattr(gvc, 'resolve_gap_versions', lambda **kwargs: ('4.21.1', '4.22.1'))
    monkeypatch.setattr(gvc, 'fetch_sippy_ga_dates', lambda: {})
    monkeypatch.setattr(gvc, 'is_ga_minor_version', lambda minor, ga_dates: target_is_ga)
    with patch.object(gvc.subprocess, 'run', side_effect=stub):
        with pytest.raises(SystemExit) as exit_info:
            gvc.main()

    reports = list(tmp_path.glob('gap-analysis-versions-channels_*.json'))
    assert len(reports) == 1
    return exit_info.value.code, json.loads(reports[0].read_text())


def test_consumer_path_pass_carries_marketplace_evidence(tmp_path, monkeypatch):
    stub = CliStub(_ocm_payload([_version_record('4.22.1'), _version_record('4.21.1')]),
                   rosa_stdout="VERSION  DEFAULT\n4.22.1   yes\n4.21.1   no\n")
    exit_code, report = _run_main(tmp_path, monkeypatch, stub)

    assert exit_code == 0
    assert report['validation_result'] == 'PASS'
    evidence = report['summary']['marketplace_ocm_query_evidence']
    assert evidence['record_resolution']['aws']['target'] == gvc.MKT_ENABLED
    assert evidence['record_resolution']['gcp']['target'] == gvc.MKT_ENABLED
    assert 'attempts' not in evidence
    # The full attempt list stays on the marketplace section of the artifact.
    assert report['marketplace']['ocm_query_evidence']['attempts']
    # HTML is generated from the same report data without GAP_FULL_REPORT.
    assert list(tmp_path.glob('gap-analysis-versions-channels_*.html'))


def test_consumer_path_fail_is_unchanged_and_explains_itself(tmp_path, monkeypatch):
    stub = CliStub(_ocm_payload([_version_record('4.22.1', rosa_enabled=False, gcp_enabled=False),
                                 _version_record('4.21.1')]),
                   rosa_stdout="VERSION  DEFAULT\n4.22.1   yes\n")
    exit_code, report = _run_main(tmp_path, monkeypatch, stub)

    assert exit_code == 1
    assert report['validation_result'] == 'FAIL'
    assert any('ROSA Classic' in err for err in report['validation_errors'])
    resolution = report['summary']['marketplace_ocm_query_evidence']['record_resolution']
    assert resolution['aws']['target'] == gvc.MKT_DISABLED
    assert resolution['gcp']['target'] == gvc.MKT_DISABLED


def test_consumer_path_lookup_failure_keeps_the_same_verdict(tmp_path, monkeypatch):
    """A failed marketplace lookup still FAILs a GA target — only the evidence is new."""
    stub = CliStub(FakeCompleted(returncode=1, stderr='token refresh failed'),
                   rosa_stdout="VERSION  DEFAULT\n4.22.1   yes\n")
    exit_code, report = _run_main(tmp_path, monkeypatch, stub)

    assert exit_code == 1
    assert report['validation_result'] == 'FAIL'
    resolution = report['summary']['marketplace_ocm_query_evidence']['record_resolution']
    assert resolution['aws']['target'] == gvc.MKT_LOOKUP_FAILED
    assert report['summary']['marketplace_ocm_query_evidence']['summary']['error_kinds']
