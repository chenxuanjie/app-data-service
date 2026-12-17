import hashlib
import importlib
import json
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def ghcr(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    return importlib.import_module("ghcr_metadata")


@pytest.mark.parametrize(
    ("event", "ref", "mode"),
    [
        ("push", "refs/heads/feature/catalog", None),
        ("push", "refs/heads/develop", None),
        ("push", "refs/heads/main", None),
        ("push", "refs/tags/api-nas-v0.11.0", None),
        ("push", "refs/tags/api-nas-v0.10.99", None),
        ("workflow_dispatch", "refs/heads/feature/catalog", None),
        ("workflow_dispatch", "refs/heads/develop", "publish-nas"),
    ],
)
def test_push_and_default_dispatch_publish_nas(ghcr, event, ref, mode):
    image, tag, publish = ghcr.image_metadata("Owner/API", "a" * 40, ref, "0.11.0", event, mode)
    assert image == "ghcr.io/owner/api"
    assert tag == f"{image}:nas"
    assert publish is True


@pytest.mark.parametrize(
    ("event", "ref", "mode"),
    [
        ("pull_request", "refs/pull/12/merge", None),
        ("pull_request", "refs/pull/12/merge", "publish-nas"),
        ("workflow_dispatch", "refs/heads/develop", "build"),
        ("schedule", "refs/heads/develop", None),
    ],
)
def test_pull_requests_and_build_mode_never_publish(ghcr, event, ref, mode):
    image, tag, publish = ghcr.image_metadata("Owner/API", "a" * 40, ref, "0.11.0", event, mode)
    assert image == "ghcr.io/owner/api"
    assert tag == f"{image}:build-{'a' * 40}"
    assert publish is False


def test_metadata_outputs_and_validation_errors(ghcr):
    outputs = ghcr.metadata_outputs(
        "chenxuanjie/app-data-service",
        "b" * 40,
        "refs/heads/feature/ghcr-unified-nas",
        "0.11.0",
        "push",
    )
    assert outputs == {
        "image": "ghcr.io/chenxuanjie/app-data-service",
        "version": "0.11.0",
        "build_tag": f"ghcr.io/chenxuanjie/app-data-service:build-{'b' * 40}",
        "channel_tag": "ghcr.io/chenxuanjie/app-data-service:nas",
        "tag": "ghcr.io/chenxuanjie/app-data-service:nas",
        "delivery_mode": "publish-nas",
        "publish": "true",
    }
    with pytest.raises(ValueError, match="Unknown image delivery mode"):
        ghcr.image_metadata("owner/api", "a" * 40, "refs/heads/main", "0.11.0", "push", "push")


def test_validate_inspection_enforces_platform_user_cmd_and_labels(ghcr):
    commit = "c" * 40
    image_id = "sha256:" + "1" * 64
    base = {
        "Id": image_id,
        "Os": "linux",
        "Architecture": "amd64",
        "Config": {
            "User": "10001:10001",
            "Cmd": ["app-data", "serve"],
            "Labels": {
                "org.opencontainers.image.source": "https://github.com/chenxuanjie/app-data-service",
                "org.opencontainers.image.revision": commit,
                "org.opencontainers.image.version": "0.11.0",
            },
        },
    }
    assert (
        ghcr.validate_inspection(
            base,
            repository="chenxuanjie/app-data-service",
            commit=commit,
            version="0.11.0",
        )
        == image_id
    )

    bad_arch = {**base, "Architecture": "arm64"}
    with pytest.raises(ValueError, match="platform"):
        ghcr.validate_inspection(
            bad_arch, repository="chenxuanjie/app-data-service", commit=commit, version="0.11.0"
        )

    bad_user = {**base, "Config": {**base["Config"], "User": "0:0"}}
    with pytest.raises(ValueError, match="10001:10001"):
        ghcr.validate_inspection(
            bad_user, repository="chenxuanjie/app-data-service", commit=commit, version="0.11.0"
        )

    bad_rev = {
        **base,
        "Config": {
            **base["Config"],
            "Labels": {**base["Config"]["Labels"], "org.opencontainers.image.revision": "d" * 40},
        },
    }
    with pytest.raises(ValueError, match="revision"):
        ghcr.validate_inspection(
            bad_rev, repository="chenxuanjie/app-data-service", commit=commit, version="0.11.0"
        )


def test_write_delivery_record_writes_manifest_and_checksums(ghcr, tmp_path):
    commit = "e" * 40
    image_id = "sha256:" + "2" * 64
    digest = "sha256:" + "3" * 64
    validation_path = tmp_path / "validation.json"
    validation_path.write_text(json.dumps({"passed": True, "checks": ["smoke"]}), encoding="utf-8")

    published = ghcr.write_delivery_record(
        mode="publish-nas",
        image="ghcr.io/chenxuanjie/app-data-service",
        tag="ghcr.io/chenxuanjie/app-data-service:nas",
        version="0.11.0",
        commit=commit,
        image_id=image_id,
        digest=digest,
        validation_path=validation_path,
        output_dir=tmp_path,
    )
    assert published["published"] is True
    assert published["nasChannelPublished"] is True
    assert published["images"]["api"]["reference"] == (
        f"ghcr.io/chenxuanjie/app-data-service@{digest}"
    )

    checksums = (tmp_path / "checksums.sha256").read_text(encoding="utf-8").splitlines()
    expected = {
        name: hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
        for name in ("release.json", "validation.json")
    }
    assert checksums == [f"{expected[name]}  {name}" for name in sorted(expected)]

    build_dir = tmp_path / "build-only"
    built = ghcr.write_delivery_record(
        mode="build",
        image="ghcr.io/chenxuanjie/app-data-service",
        tag=f"ghcr.io/chenxuanjie/app-data-service:build-{commit}",
        version="0.11.0",
        commit=commit,
        image_id=image_id,
        validation_path=validation_path,
        output_dir=build_dir,
    )
    assert built["published"] is False
    assert built["nasChannelPublished"] is False
    assert "reference" not in built["images"]["api"]

    with pytest.raises(ValueError, match="digest"):
        ghcr.write_delivery_record(
            mode="publish-nas",
            image="ghcr.io/chenxuanjie/app-data-service",
            tag="ghcr.io/chenxuanjie/app-data-service:nas",
            version="0.11.0",
            commit=commit,
            image_id=image_id,
            digest="",
            validation_path=validation_path,
            output_dir=tmp_path,
        )


def test_docker_publish_workflow_matches_unified_nas_contract():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/docker-publish.yml").read_text(encoding="utf-8")
    )
    triggers = workflow.get("on", workflow.get(True))
    assert triggers["push"]["branches"] == ["**"]
    assert triggers["push"]["tags"] == ["api-nas-v*"]
    assert "**/*.md" in triggers["push"]["paths-ignore"]
    delivery = triggers["workflow_dispatch"]["inputs"]["delivery_mode"]
    assert delivery["options"] == ["publish-nas", "build"]
    assert delivery["default"] == "publish-nas"
    steps = workflow["jobs"]["image"]["steps"]
    uses = [step["uses"] for step in steps if "uses" in step]
    assert uses and all("@" in ref and len(ref.split("@", 1)[1]) == 40 for ref in uses)
    names = [step["name"] for step in steps]
    assert names.index("Verify the built API image before publishing") < names.index(
        "Publish verified NAS channel image"
    )
    cache_step = next(
        step for step in steps if step["name"] == "Restore locked Linux Python wheels cache"
    )
    assert cache_step["with"]["path"] == ".docker-wheels"
    assert "requirements-runtime.lock" in cache_step["with"]["key"]
    assert "base_image_key" in cache_step["with"]["key"]
    wheels_step = next(
        step for step in steps if step["name"] == "Prepare locked Linux Python wheels"
    )
    assert wheels_step["if"] == "steps.wheels-cache.outputs.cache-hit != 'true'"


def test_dockerfile_stabilizes_dependency_layer_timestamps():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "--prefix=/install/usr/local" in dockerfile
    assert "find /install -depth -exec touch -h -d @0 {} +" in dockerfile
    assert "COPY --link --from=dependencies /install/ /" in dockerfile
