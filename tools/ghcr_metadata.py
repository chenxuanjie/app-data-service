"""Select the only published tag, or a local build tag for verification."""

import os
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def image_metadata(repository, revision, ref, version, event, mode="build"):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("GitHub repository must be owner/name")
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Expected the complete checked-out Git commit")
    image = "ghcr.io/" + repository.lower()
    if mode not in {"build", "publish-nas"}:
        raise ValueError("Unknown image delivery mode")
    release_tag = ref.startswith("refs/tags/api-nas-v")
    if release_tag and ref != f"refs/tags/api-nas-v{version}":
        raise ValueError("NAS release tag must match the pyproject.toml version")
    publish = (event == "push" and release_tag) or (
        event == "workflow_dispatch" and mode == "publish-nas"
    )
    tag = f"{image}:nas" if publish else f"{image}:build-{revision}"
    return image, tag, publish


def main():
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    image, tag, publish = image_metadata(
        os.environ["GITHUB_REPOSITORY"],
        os.environ["GITHUB_SHA"],
        os.environ["GITHUB_REF"],
        version,
        os.environ["GITHUB_EVENT_NAME"],
        os.environ.get("DELIVERY_MODE") or "build",
    )
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(
            f"image={image}\nversion={version}\ntag={tag}\npublish={str(publish).lower()}\n"
        )
    print(f"Image tag: {tag}")


if __name__ == "__main__":
    main()
