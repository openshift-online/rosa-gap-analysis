from prow_artifacts import (
    ARTIFACT_HTTP_BASES,
    GCS_HTTP_BASE,
    GCSWEB_BASE,
    _load_artifact,
    osd_gcp_skip_reason,
    snapshot_artifact_urls,
)


def test_osd_gcp_skip_reason_none_for_4x_and_50():
    # 5.0 supports GCP, so no policy skip for 4.x or 5.0.
    assert osd_gcp_skip_reason("4.22", "4.23") is None
    assert osd_gcp_skip_reason("4.22", "5.0") is None
    assert osd_gcp_skip_reason("5.0") is None


def test_osd_gcp_skip_reason_for_51_plus():
    # 5.1+ is AWS/STS-only — OSD GCP is skipped by policy.
    reason = osd_gcp_skip_reason("4.23", "5.1")
    assert reason is not None
    assert "5.1" in reason
    assert "AWS/STS-only" in reason
    # Only the unsupported minor is named, not the 4.x side.
    assert "4.23" not in reason
    assert osd_gcp_skip_reason("5.2") is not None


def test_artifact_http_bases_use_public_bucket():
    assert "test-platform-results-public" in GCS_HTTP_BASE
    assert "test-platform-results-public" in GCSWEB_BASE
    assert GCS_HTTP_BASE.startswith("https://storage.googleapis.com/")
    assert GCSWEB_BASE.startswith("https://gcs.ci.openshift.org/")
    assert ARTIFACT_HTTP_BASES[0] == GCS_HTTP_BASE


def test_snapshot_artifact_urls_prefer_public_gcs():
    urls = snapshot_artifact_urls(
        "periodic-ci-openshift-online-rosa-e2e-main-periodics-rosa-hcp-e2e-staging-stable-4-22",
        "2104421402961514496",
        "rosa-hcp-e2e-staging-stable-4-22",
        "metadata.json",
        "rosa-gap-analysis-api-resources-and-crd",
    )
    assert urls[0].startswith(GCS_HTTP_BASE)
    assert "test-platform-results-public" in urls[0]
    assert "storage.googleapis.com/test-platform-results/" not in "".join(urls)
    assert "gcsweb-ci.apps.ci.l2s4.p1.openshiftapps.com" not in "".join(urls)


def test_load_artifact_uses_first_successful_public_url():
    payload, url = _load_artifact(
        "job",
        "1",
        "test",
        "metadata.json",
        "step",
        lambda fetched: {"ok": True} if "test-platform-results-public" in fetched else None,
    )
    assert payload == {"ok": True}
    assert url.startswith(GCS_HTTP_BASE)
