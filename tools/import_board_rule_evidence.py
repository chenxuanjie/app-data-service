"""Build the local Exploding Kittens runtime index from a current Skill release."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from app_data_service.modules.board_game_agent.rule_evidence import GAME_ID, EvidenceIndex

# The aliases help retrieval only. Evidence still comes from the released chunk.
GLOSSARY = {
    r"defuses?": ("拆除牌", "拆弹牌", "拆炸弹", "拆除卡", "拆彈牌"),
    r"play and discard a defuse|play a defuse": ("用拆除牌", "使用拆除牌", "使用拆弹牌"),
    r"leftover defuses?|remaining defuse": ("额外拆除牌", "剩余拆除牌", "放回牌堆", "洗回牌堆"),
    r"five[- ]player": ("5人局", "5人开局"),
    r"attack(?:s|ed)?": ("攻击牌", "被攻击", "攻擊牌", "被攻擊"),
    r"owed turns?|remaining untaken turns": ("剩余回合", "欠下的回合"),
    r"special combo(?:s)?|two of a kind|three of a kind": ("特殊组合", "发动组合", "特殊組合"),
    r"same title|matching cat cards": ("同名牌", "相同牌", "配对"),
    r"skip(?:s)?": ("跳过牌", "跳过卡", "跳過卡"),
    r"nope(?:s)?": ("否决牌", "取消牌", "否決牌"),
    r"exploding kittens?": ("爆炸猫牌", "炸弹猫牌", "爆炸貓牌"),
    r"see the future": ("预见未来", "預見未來"),
    r"shuffle": ("洗牌",),
    r"favor": ("帮忙牌", "人情牌"),
    r"draw pile": ("抽牌堆",),
    r"discard pile": ("弃牌堆", "棄牌堆"),
}
REVISION_ALIASES = {"lons-202504-79": ["2025 英文版", "2025 English edition"]}


def _contained(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or Path(relative).is_absolute():
        raise ValueError("Path escapes the knowledge directory")
    return path


def _signature(data: bytes) -> list:
    return [hashlib.sha256(data).hexdigest(), len(data)]


def _pdf_pages(path: Path, pdfinfo: str) -> int:
    result = subprocess.run(
        [pdfinfo, str(path)],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=20,
        check=True,
    )
    match = re.search(r"^Pages:\s+([1-9]\d*)\s*$", result.stdout, re.MULTILINE)
    if not match:
        raise ValueError(f"Unable to determine physical PDF page count: {path.name}")
    return int(match[1])


def build_index(workspace: Path, plan: dict, pdfinfo: str) -> EvidenceIndex:
    if (
        plan.get("format") != "board-game-knowledge.import-plan"
        or plan.get("schema_version") != 1
        or plan.get("game_id") != GAME_ID
        or plan.get("status") != "ready"
        or plan.get("delivery_scope") != "personal-local"
        or plan.get("base_release_id") is not None
        or not re.fullmatch(r"[a-f0-9]{64}", plan.get("release_id") or "")
    ):
        raise ValueError("A current, full personal-local import plan is required")
    game = (workspace / "games" / GAME_ID).resolve()
    release_id = plan["release_id"]
    chunks_path = f"state/releases/{release_id}/chunks.jsonl"
    if plan.get("chunks_path") != chunks_path:
        raise ValueError("Unexpected released chunk path")
    root = _contained(game, chunks_path).parent
    manifest = json.loads(_contained(root, "release.json").read_bytes())
    if (
        manifest.get("format") != "board-game-knowledge.release"
        or manifest.get("schema_version") != 2
        or manifest.get("game_id") != GAME_ID
        or manifest.get("workspace_id") != plan["workspace_id"]
        or manifest.get("release_id") != release_id
        or manifest.get("delivery_scope") != plan["delivery_scope"]
    ):
        raise ValueError("Release manifest does not match the import plan")

    def checked(relative):
        data = _contained(root, relative).read_bytes()
        if _signature(data) != manifest["files"].get(relative):
            raise ValueError(f"Release checksum mismatch: {relative}")
        return data

    identity = json.loads(checked("stages/01/result.json"))["data"]["identity"]
    records = json.loads(checked("stages/02/result.json"))["data"]["sources"]
    sources = {row["id"]: row for row in records}
    editions = {row["id"] for row in identity["releases"]}
    rulesets = {row["id"]: row for row in identity["rulesets"]}
    pages = {}
    chunks = []
    used_revisions = set()
    for line in checked("chunks.jsonl").splitlines():
        chunk = json.loads(line)
        scope = chunk["applicability"]
        if (
            chunk["content_type"] != "rule"
            or scope["status"] != "known"
            or set(scope["release_ids"]) - editions
            or set(scope["ruleset_ids"]) - rulesets.keys()
        ):
            raise ValueError(f"Unsupported rule scope: {chunk['id']}")
        refs = []
        for source_id, page in dict.fromkeys(
            (ref["source_id"], ref["locator"]["page"]) for ref in chunk["evidence"]
        ):
            source = sources[source_id]
            if source_id not in pages:
                pdf = _contained(game, source["raw_path"])
                if _signature(pdf.read_bytes()) != [source["sha256"], source["size_bytes"]]:
                    raise ValueError(f"Original checksum mismatch: {source_id}")
                pages[source_id] = _pdf_pages(pdf, pdfinfo)
            if type(page) is not int or not 1 <= page <= pages[source_id]:
                raise ValueError(f"Invalid physical page for {source_id}")
            refs.append(
                {
                    "source_id": source_id,
                    "title": source.get("title") or identity["title"],
                    "url": source["retrieved_url"] or source["source_url"],
                    "language": source["language"],
                    "file_sha256": source["sha256"],
                    "page": page,
                }
            )
        terms = {
            alias
            for pattern, aliases in GLOSSARY.items()
            if re.search(r"\b(?:" + pattern + r")\b", chunk["content"], re.IGNORECASE)
            for alias in aliases
        }
        used_revisions.update(scope["ruleset_ids"])
        chunks.append(
            {
                "id": chunk["id"],
                "content": chunk["content"],
                "edition_ids": scope["release_ids"],
                "ruleset_ids": scope["ruleset_ids"],
                "sources": refs,
                "search_terms": sorted(terms),
            }
        )
    if sorted(row["id"] for row in chunks) != sorted(plan["upsert_ids"]):
        raise ValueError("Released chunks do not match the import plan")
    return EvidenceIndex.model_validate(
        {
            "protocol": 1,
            "game_id": GAME_ID,
            "release_id": release_id,
            "chunks": chunks,
            "revisions": [
                {
                    "id": key,
                    "label": rulesets[key]["revision"],
                    "aliases": REVISION_ALIASES.get(key, []),
                }
                for key in sorted(used_revisions)
            ],
        }
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--pipeline", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--pdfinfo", default="pdfinfo")
    args = parser.parse_args()
    workspace = args.workspace.resolve()
    plan_command = [
        sys.executable,
        "-B",
        str(args.pipeline.resolve()),
        "--workspace",
        str(workspace),
        "--game",
        GAME_ID,
        "import-plan",
    ]

    def import_plan():
        return json.loads(subprocess.check_output(plan_command, encoding="utf-8", timeout=60))

    try:
        plan = import_plan()
        index = build_index(workspace, plan, args.pdfinfo)
        output = args.output_dir.resolve()
        output.mkdir(parents=True, exist_ok=True)
        destination = output / f"{GAME_ID}.json"
        with tempfile.NamedTemporaryFile(dir=output, delete=False) as temp:
            staged = Path(temp.name)
        try:
            data = index.model_dump_json().encode("utf-8")
            staged.write_bytes(data)
            if import_plan() != plan:
                raise ValueError(
                    "Import plan changed during indexing. Retry with the current release"
                )
            os.replace(staged, destination)
        finally:
            staged.unlink(missing_ok=True)
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Rule evidence import failed: {error}\n")
    print(f"{index.release_id} · {len(index.chunks)} chunks · {destination}")


if __name__ == "__main__":
    main()
