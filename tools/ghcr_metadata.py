"""Select GHCR tags, verify the built API image, and record delivery artifacts."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHA_RE = re.compile(r"[0-9a-f]{40}")
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:[.-][0-9A-Za-z.-]+)?")

CONTAINER_SMOKE_PYTHON = """
import os
import subprocess
import sys
from pathlib import Path

assert os.getuid() == 10001 and os.getgid() == 10001, (os.getuid(), os.getgid())
for data_dir in ("/data/board-library", "/data/app-releases", "/data/community-media"):
    path = Path(data_dir)
    assert path.is_dir() and os.access(path, os.R_OK | os.W_OK | os.X_OK), data_dir

app_root = Path("/app")
for forbidden in (".git", ".local", "tests", ".docker-wheels"):
    assert not (app_root / forbidden).exists(), f"Unexpected file in image: {forbidden}"

import alembic
import fastapi
import httpx
import langgraph
import psycopg
import uvicorn
from alembic.config import Config
from alembic.script import ScriptDirectory
from PIL import features as pil_features

import app_data_service.api
import app_data_service.cli
import app_data_service.modules.board_game_agent.community_media
import app_data_service.modules.board_game_agent.library_v2_import
import app_data_service.modules.board_game_agent.rule_agent
import app_data_service.modules.board_game_agent.rule_search
from app_data_service.modules.registry import installed_applications

assert pil_features.check("webp"), "Pillow WebP codec missing"

definitions = installed_applications().definitions
assert definitions, "No applications registered"
heads = ScriptDirectory.from_config(Config("/app/alembic.ini")).get_heads()
assert len(heads) == 1, f"Expected single Alembic head, got {heads}"

for command in (["app-data", "--help"], ["board-agent", "--help"]):
    completed = subprocess.run(command, check=False, capture_output=True, text=True)
    assert completed.returncode == 0, (command, completed.stderr)

fail_fast = subprocess.run(
    ["app-data", "serve"],
    check=False,
    capture_output=True,
    text=True,
    env={k: v for k, v in os.environ.items() if k != "APP_DATA_MIGRATION_URL"},
)
assert fail_fast.returncode != 0 and "APP_DATA_MIGRATION_URL" in (
    fail_fast.stderr + fail_fast.stdout
), (fail_fast.returncode, fail_fast.stderr, fail_fast.stdout)

print(heads[0])
""".strip()


def image_metadata(repository, revision, ref, version, event, mode=None):
    if not REPO_RE.fullmatch(repository):
        raise ValueError("GitHub repository must be owner/name")
    if not SHA_RE.fullmatch(revision):
        raise ValueError("Expected the complete checked-out Git commit")
    if not VERSION_RE.fullmatch(version):
        raise ValueError("Expected a valid semantic version in pyproject.toml")
    if mode is not None and mode not in {"build", "publish-nas"}:
        raise ValueError("Unknown image delivery mode")

    image = "ghcr.io/" + repository.lower()
    if event == "pull_request":
        delivery_mode = "build"
    elif event == "workflow_dispatch":
        delivery_mode = mode or "publish-nas"
    elif event == "push":
        delivery_mode = "publish-nas"
    else:
        delivery_mode = "build"

    publish = delivery_mode == "publish-nas"
    tag = f"{image}:nas" if publish else f"{image}:build-{revision}"
    return image, tag, publish


def metadata_outputs(repository, revision, ref, version, event, mode=None):
    image, tag, publish = image_metadata(repository, revision, ref, version, event, mode)
    return {
        "image": image,
        "version": version,
        "build_tag": f"{image}:build-{revision}",
        "channel_tag": f"{image}:nas",
        "tag": tag,
        "delivery_mode": "publish-nas" if publish else "build",
        "publish": str(publish).lower(),
    }


def validate_inspection(inspection, *, repository, commit, version, platform="linux/amd64"):
    if not REPO_RE.fullmatch(repository):
        raise ValueError("GitHub repository must be owner/name")
    if not SHA_RE.fullmatch(commit):
        raise ValueError("Expected a 40-character Git commit SHA")
    if not VERSION_RE.fullmatch(version):
        raise ValueError("Expected a semantic version")

    actual_platform = f"{inspection.get('Os')}/{inspection.get('Architecture')}"
    if actual_platform != platform:
        raise ValueError(f"Expected image platform {platform}, got {actual_platform}")

    config = inspection.get("Config") or {}
    if config.get("User") != "10001:10001":
        raise ValueError(f"Expected non-root user 10001:10001, got {config.get('User')!r}")
    if config.get("Cmd") != ["app-data", "serve"]:
        raise ValueError(f"Unexpected container Cmd: {config.get('Cmd')!r}")

    labels = config.get("Labels") or {}
    expected_source = f"https://github.com/{repository}"
    if labels.get("org.opencontainers.image.source") != expected_source:
        raise ValueError("Image source label does not match repository")
    if labels.get("org.opencontainers.image.revision") != commit:
        raise ValueError("Image revision label does not match checked-out commit")
    if labels.get("org.opencontainers.image.version") != version:
        raise ValueError("Image version label does not match pyproject.toml version")

    image_id = inspection.get("Id", "")
    if not DIGEST_RE.fullmatch(image_id):
        raise ValueError("Invalid inspected image ID")
    return image_id


def verify_image(image_ref, *, repository, commit, version, output, github_output=None):
    inspected = json.loads(
        subprocess.check_output(["docker", "image", "inspect", image_ref], text=True)
    )
    if not inspected:
        raise ValueError(f"Image not found locally: {image_ref}")
    image_id = validate_inspection(
        inspected[0], repository=repository, commit=commit, version=version
    )
    smoke = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--pull",
            "never",
            "--platform",
            "linux/amd64",
            image_ref,
            "python",
            "-c",
            CONTAINER_SMOKE_PYTHON,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    alembic_head = smoke.stdout.strip().splitlines()[-1]
    validation = {
        "passed": True,
        "platform": "linux/amd64",
        "imageId": image_id,
        "sourceRevision": commit,
        "applicationVersion": version,
        "alembicHead": alembic_head,
        "checks": [
            "platform linux/amd64",
            "OCI labels match repository, commit, and version",
            "non-root runtime user 10001:10001 and writable data directories",
            "no git, test, or local artifacts leaked into /app",
            "runtime dependencies, FastAPI registry, and single Alembic head",
            "CLI entrypoints app-data and board-agent",
            "app-data serve fails fast without APP_DATA_MIGRATION_URL",
        ],
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(validation, indent=2) + "\n", encoding="utf-8")
    if github_output is not None:
        with github_output.open("a", encoding="utf-8") as handle:
            handle.write(f"image_id={image_id}\nalembic_head={alembic_head}\n")
    print(json.dumps(validation, indent=2))
    return validation


def write_delivery_record(
    *,
    mode,
    image,
    tag,
    version,
    commit,
    image_id,
    validation_path,
    output_dir,
    digest="",
    platform="linux/amd64",
):
    if mode not in {"publish-nas", "build"}:
        raise ValueError("Unsupported delivery mode")
    if not SHA_RE.fullmatch(commit):
        raise ValueError("Expected a 40-character Git commit SHA")
    if not DIGEST_RE.fullmatch(image_id):
        raise ValueError("Expected a sha256 image ID")
    validation = json.loads(validation_path.read_text(encoding="utf-8"))
    if validation.get("passed") is not True:
        raise ValueError("Refusing to record delivery without a passing validation report")

    published = mode == "publish-nas"
    if published:
        if not DIGEST_RE.fullmatch(digest):
            raise ValueError("Published delivery requires a valid registry manifest digest")
        reference = f"{image}@{digest}"
    else:
        reference = None

    output_dir.mkdir(parents=True, exist_ok=True)
    target_validation = output_dir / "validation.json"
    if validation_path.resolve() != target_validation.resolve():
        target_validation.write_text(validation_path.read_text(encoding="utf-8"), encoding="utf-8")

    record = {
        "schemaVersion": 1,
        "service": "app-data-service",
        "applicationVersion": version,
        "sourceRevision": commit,
        "dirtySource": False,
        "platform": platform,
        "published": published,
        "nasChannelPublished": published,
        "realNasDeployed": False,
        "images": {
            "api": {
                "tag": tag,
                "imageId": image_id,
                "sourceRevision": commit,
                **({"reference": reference} if reference else {}),
            }
        },
    }
    (output_dir / "release.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    checksums = "".join(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
        for path in sorted(output_dir.iterdir())
        if path.is_file() and path.name != "checksums.sha256"
    )
    (output_dir / "checksums.sha256").write_text(checksums, encoding="utf-8")
    print(json.dumps(record, indent=2))
    return record


def _select_from_env():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    raw_mode = os.environ.get("DELIVERY_MODE") or None
    outputs = metadata_outputs(
        os.environ["GITHUB_REPOSITORY"],
        os.environ["GITHUB_SHA"],
        os.environ["GITHUB_REF"],
        version,
        os.environ["GITHUB_EVENT_NAME"],
        raw_mode,
    )
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        for key, value in outputs.items():
            output.write(f"{key}={value}\n")
    print(f"Delivery mode: {outputs['delivery_mode']} | Target tag: {outputs['tag']}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command")

    subparsers.add_parser("select", help="Select delivery mode and tags from GitHub Actions env")

    verify_parser = subparsers.add_parser("verify", help="Smoke-test a built local API image")
    verify_parser.add_argument("--image", required=True)
    verify_parser.add_argument("--repository", required=True)
    verify_parser.add_argument("--commit", required=True)
    verify_parser.add_argument("--version", required=True)
    verify_parser.add_argument("--output", type=Path, required=True)
    verify_parser.add_argument("--github-output", type=Path)

    record_parser = subparsers.add_parser("record", help="Write release.json and checksums.sha256")
    record_parser.add_argument("--mode", choices=("publish-nas", "build"), required=True)
    record_parser.add_argument("--image", required=True)
    record_parser.add_argument("--tag", required=True)
    record_parser.add_argument("--version", required=True)
    record_parser.add_argument("--commit", required=True)
    record_parser.add_argument("--image-id", required=True)
    record_parser.add_argument("--digest", default="")
    record_parser.add_argument("--validation", type=Path, required=True)
    record_parser.add_argument("--output", type=Path, required=True)

    args = parser.parse_args(argv)
    if args.command in (None, "select"):
        _select_from_env()
    elif args.command == "verify":
        verify_image(
            args.image,
            repository=args.repository,
            commit=args.commit,
            version=args.version,
            output=args.output,
            github_output=args.github_output,
        )
    else:
        write_delivery_record(
            mode=args.mode,
            image=args.image,
            tag=args.tag,
            version=args.version,
            commit=args.commit,
            image_id=args.image_id,
            digest=args.digest,
            validation_path=args.validation,
            output_dir=args.output,
        )


if __name__ == "__main__":
    main()
