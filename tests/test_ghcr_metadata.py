import importlib

import pytest


@pytest.fixture
def metadata(monkeypatch):
    monkeypatch.syspath_prepend("tools")
    return importlib.import_module("ghcr_metadata").image_metadata


@pytest.mark.parametrize(
    ("event", "ref"),
    [
        ("push", "refs/heads/feature/catalog"),
        ("push", "refs/heads/main"),
        ("push", "refs/tags/v0.5.0"),
        ("pull_request", "refs/pull/12/merge"),
        ("workflow_dispatch", "refs/heads/main"),
    ],
)
def test_ordinary_runs_use_unpublished_build_tag(metadata, event, ref):
    image, tag, publish = metadata("Owner/API", "a" * 40, ref, "0.5.0", event)
    assert image == "ghcr.io/owner/api"
    assert tag == f"{image}:build-{'a' * 40}"
    assert publish is False


def test_nas_release_tag_matches_project_version_and_publishes_nas(metadata):
    with pytest.raises(ValueError, match="must match"):
        metadata("owner/api", "a" * 40, "refs/tags/api-nas-v0.4.0", "0.5.0", "push")
    image, tag, publish = metadata(
        "owner/api", "a" * 40, "refs/tags/api-nas-v0.5.0", "0.5.0", "push"
    )
    assert tag == f"{image}:nas"
    assert publish is True


def test_explicit_dispatch_publishes_nas(metadata):
    image, tag, publish = metadata(
        "owner/api", "a" * 40, "refs/heads/main", "0.5.0", "workflow_dispatch", "publish-nas"
    )
    assert tag == f"{image}:nas"
    assert publish is True
