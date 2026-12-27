"""Adapt the trusted v3.9 Skill compiler output to a versioned catalog batch."""

import hashlib
import json
import math
import os
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit

from . import catalog_models as m
from .catalog_import import (
    _inventory_files,
    _json_object,
    _resource,
    digest_file,
    identifier,
    register_generated_faq_resource,
    safe_path,
)
from .generated_faq import ORDER, compile_reader_faq, source_row

BUNDLE_FILE = "bundle.json"
BUNDLE_FORMAT = "board_library_v2_precompiled"
BUNDLE_SCHEMA_VERSION = 1
MAX_BUNDLE_BYTES = 16 * 1024 * 1024
SHA256_HEX = 64
_RECT_KEYS = frozenset(("page", "x0", "y0", "x1", "y1"))
_MAX_EVIDENCE_RECTS = 12
_MAX_ANCHOR_TEXT_LENGTH = 160


def _compile(plan, game_id, compiler):
    script = compiler or os.environ.get("BOARD_LIBRARY_COMPILER")
    if not script or not (path := Path(script)).is_file():
        raise ValueError("library_v2_compiler_required")
    python = os.environ.get("BOARD_LIBRARY_COMPILER_PYTHON", sys.executable)
    result = subprocess.run(
        [
            python,
            "-B",
            str(path.resolve()),
            "compile",
            "--library",
            str(plan.source),
            "--game",
            game_id,
        ],
        capture_output=True,
        encoding="utf-8",
        timeout=600,
        check=False,
    )
    if result.returncode:
        # Compiler diagnostics stay local. They may contain original paths or excerpts.
        raise ValueError("library_v2_compile_failed")
    if len(result.stdout) > 16 * 1024 * 1024:
        raise ValueError("library_v2_compile_budget")
    (record,) = json.loads(result.stdout)
    if record["game"]["schema_version"] != 2 or record["game"]["id"] != game_id:
        raise ValueError("library_v2_identity_mismatch")
    return record


def _web_url(value):
    if not value:
        return None
    parsed = urlsplit(value)
    if parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password:
        return value
    return None


def _validate_rects(raw, page_start, page_end):
    if (
        type(page_start) is not int
        or type(page_end) is not int
        or page_start < 1
        or page_end < page_start
    ):
        raise ValueError("library_v2_invalid_evidence_rects")
    if not isinstance(raw, list) or not 1 <= len(raw) <= _MAX_EVIDENCE_RECTS:
        raise ValueError("library_v2_invalid_evidence_rects")
    normalized = []
    for item in raw:
        if not isinstance(item, dict) or item.keys() != _RECT_KEYS:
            raise ValueError("library_v2_invalid_evidence_rects")
        page = item["page"]
        if type(page) is not int or not page_start <= page <= page_end:
            raise ValueError("library_v2_invalid_evidence_rects")
        coords = {}
        for axis in ("x0", "y0", "x1", "y1"):
            value = item[axis]
            if type(value) not in (int, float):
                raise ValueError("library_v2_invalid_evidence_rects")
            number = float(value)
            if not math.isfinite(number):
                raise ValueError("library_v2_invalid_evidence_rects")
            coords[axis] = number
        if not (
            0.0 <= coords["x0"] < coords["x1"] <= 1.0 and 0.0 <= coords["y0"] < coords["y1"] <= 1.0
        ):
            raise ValueError("library_v2_invalid_evidence_rects")
        normalized.append({"page": page, **coords})
    return normalized


def _validate_anchor_text(raw):
    if not isinstance(raw, str):
        raise ValueError("library_v2_invalid_evidence_anchor_text")
    stripped = raw.strip()
    if not 1 <= len(stripped) <= _MAX_ANCHOR_TEXT_LENGTH:
        raise ValueError("library_v2_invalid_evidence_anchor_text")
    return stripped


def _reference(ref, sources, key, *, allow_summary=False):
    source = sources[ref["source_id"]]
    enabled = source["status"] == "available"
    web = ref["kind"] in ("web_page", "web_post")
    public_ai = enabled and source["visibility"] == "public" and source["ai_enabled"]
    public_file = public_ai and source["publish_file"]
    if not public_ai and not (web and allow_summary and enabled):
        return None
    has_locator = "rects" in ref or "anchor_text" in ref
    if has_locator and (ref["kind"] != "pdf" or not public_file):
        raise ValueError("library_v2_invalid_evidence_locator")
    result = {
        field: ref[field]
        for field in (
            "kind",
            "authority",
            "ruleset_id",
            "page_start",
            "page_end",
            "title",
            "author",
            "author_role",
            "posted_at",
            "retrieved_at",
            "updated_at",
        )
        if field in ref
    }
    result["source_type"] = source["kind"]
    if web:
        result["permalink"] = _web_url(ref.get("permalink"))
        if not result["permalink"]:
            return None
    # Every admitted reference has a citable identity. Only a published
    # file may expose its resource handle, digest or PDF locators.
    result["source_id"] = source["id"]
    if public_file:
        result["resource_id"] = f"{key}:source:{source['id']}"
        result["file_sha256"] = source["sha256"]
        if ref["kind"] == "pdf":
            if "rects" in ref:
                result["rects"] = _validate_rects(
                    ref["rects"], ref.get("page_start"), ref.get("page_end")
                )
            if "anchor_text" in ref:
                result["anchor_text"] = _validate_anchor_text(ref["anchor_text"])
    # The v3.9 input has a file permission and an AI permission. Neither
    # explicitly licenses redistribution of verbatim webpage excerpts.
    return result


def _add_resource(plan, key, prefix, row, *, family, kind, publish, derived=()):
    resource_id = f"{key}:{family}:{row['id']}"
    path = row["file"]
    if not path:
        return None
    _resource(
        plan,
        key,
        prefix,
        {
            "id": resource_id,
            "path": path,
            "documentType": kind,
            "sourceClass": row.get("authority", row.get("source_authority", "unknown")),
            "origin": row.get("content_origin", "original"),
            "status": {"archived": "superseded"}.get(
                row.get("status"), row.get("status", "available")
            ),
            "enabled": True,
            "aiEnabled": row.get("ai_enabled", False),
            "language": row.get("language", "none"),
            "priority": row.get("priority", 500),
            "sourceUrl": _web_url(row.get("source_url")) if publish else None,
            "imageRole": row.get("role"),
            "width": row.get("width"),
            "height": row.get("height"),
            "derivedFrom": [f"{key}:source:{source}" for source in derived],
        },
        archive=not (publish and row["visibility"] == "public"),
    )
    added = plan.rows[m.resources.name][-1]
    added["expansion_id"] = row.get("expansion_id")
    if row.get("sha256") and row["sha256"] != added["file_sha256"]:
        raise ValueError("library_v2_file_changed")
    return resource_id


def _display(plan, game):
    key = game["id"]
    display = game["display"]
    plan.rows[m.games.name].append({"id": key, "slug": game["slug"]})
    plan.rows[m.editions.name].append(
        {
            "id": key,
            "game_id": key,
            "slug": game["slug"],
            "edition_code": game["edition_code"],
            "sort_order": display["sort_order"],
            "enabled": display["enabled"],
            "card_accent": display["card_accent"],
            "external_score_text": display["score"],
            "supported_players": display["supported_players"],
            "recommended_player": display["recommended_player"],
            **m.play_details(display),
            "manifest_titles": game["titles"],
        }
    )
    for locale, value in display["locales"].items():
        plan.rows[m.texts.name].append({"edition_id": key, "locale": locale, **value})
    for position, category in enumerate(display["categories"]):
        plan.rows[m.categories.name].append(
            {
                "edition_id": key,
                "category": category,
                "position": position,
            }
        )


def _records(plan, record, prefix):
    game = record["game"]
    key = game["id"]
    sources = {row["id"]: row for row in game["sources"]}
    docs = {row["id"]: row for row in game["rule_docs"]}
    _display(plan, game)
    for position, expansion in enumerate(game.get("expansions", [])):
        relation = record["expansion_relations"][expansion["id"]]
        refs = {}
        for target, values in relation["incompatible"].items():
            refs[target] = [
                {
                    "ruleset_id": ref.get("ruleset_id"),
                    "scope": ref.get("ruleset_id")
                    or ("all" if ref["kind"] == "pdf" else "unknown"),
                    "evidence": _reference(ref, sources, key),
                }
                for ref in values
            ]
        compatible = expansion["compatible_rulesets"]
        plan.rows[m.expansions.name].append(
            {
                "edition_id": key,
                "expansion_id": expansion["id"],
                "kind": expansion["kind"],
                "titles": expansion["titles"],
                "display": expansion.get("display", {}),
                "coverage": expansion.get("coverage", {}),
                "changes": expansion.get("changes", []),
                "aliases": expansion["aliases"],
                "bgg_id": expansion.get("bgg_id"),
                "release_year": expansion.get("release_year"),
                "compatible_rulesets": [compatible] if isinstance(compatible, str) else compatible,
                "requires": expansion["requires"],
                "incompatible_with": sorted(refs),
                "incompatibility_refs": refs,
                "status": expansion["status"],
                "linked_edition_id": expansion.get("linked_edition_id"),
                "sort_order": position,
            }
        )

    positions = defaultdict(int)

    def bind(row, kind, resource_id, locale=""):
        if resource_id and not row.get("expansion_id"):
            group = kind, locale
            plan.rows[m.bindings.name].append(
                {
                    "edition_id": key,
                    "kind": kind,
                    "locale": locale,
                    "position": positions[group],
                    "path": row["file"],
                    "resource_id": resource_id,
                }
            )
            positions[group] += 1

    for row in sources.values():
        resource_id = _add_resource(
            plan,
            key,
            prefix,
            row,
            family="source",
            kind=row["kind"],
            publish=row["publish_file"],
        )
        if (
            row["kind"] == "faq"
            and row["publish_file"]
            and row["file"].lower().endswith((".md", ".markdown"))
        ):
            raise ValueError("invalid_faq_markdown_publication")
        if row["kind"] in ("rulebook", "faq") and row["publish_file"]:
            locale = {"zh-Hans": "zhHans", "zh-Hant": "zhHant"}.get(
                row["language"], row["language"]
            )
            bind(row, row["kind"], resource_id, locale)
    for row in sorted(game.get("media", []), key=lambda row: (row["priority"], row["id"])):
        resource_id = _add_resource(
            plan,
            key,
            prefix,
            row,
            family="media",
            kind="image",
            publish=row["publish_file"],
            derived=[row["derived_from"]],
        )
        if row["publish_file"] and row["role"] != "faq_inline":
            bind(row, row["role"], resource_id)
    for row in docs.values():
        doc_kind = "faq" if row["content_type"] in ("faq", "ruling") else "knowledge"
        if row["content_type"] == "ruling" and row["publish_reader_doc"]:
            has_reader_item = any(
                chunk["doc"] == row["id"] and chunk.get("reader") is True
                for chunk in record["chunks"].values()
            )
            if not has_reader_item:
                raise ValueError("ruling_reader_doc_requires_faq_v2")
        resource_id = _add_resource(
            plan,
            key,
            prefix,
            row,
            family="rule",
            kind=doc_kind,
            publish=row["publish_reader_doc"] and doc_kind != "faq",
            derived=row["derived_from"],
        )
    groups = record.get("expansion_faq", {})
    scopes = {x["id"] for x in game.get("expansions", [])}
    if not isinstance(groups, dict) or groups.keys() - scopes:
        raise ValueError("invalid_faq_scope")
    for scope_id in [None, *sorted(scopes)]:
        payload = groups.get(scope_id) if scope_id else record.get("reader_faq")
        compiled = compile_reader_faq(
            game, docs, record["chunks"].values(), sources, payload, expansion=scope_id
        )
        if compiled is not None:
            content, doc_ids = compiled
            register_generated_faq_resource(
                plan,
                key,
                content,
                language="zh-Hans",
                derived_from_doc_ids=doc_ids,
                expansion=scope_id,
            )
    for row in game["rulesets"]:
        source = sources[row["source_id"]]
        plan.rows[m.rulesets.name].append(
            {
                "edition_id": key,
                "ruleset_id": row["id"],
                "label": row["label"],
                "language": row["language"],
                "aliases": row["aliases"],
                "is_default": row["default"],
                "source_resource_id": f"{key}:source:{source['id']}" if source["file"] else None,
            }
        )

    def scope(row):
        doc = docs[row["doc"]]
        qa = row.get("content_type") == "faq" or "reader" in row or "content_processing" in row
        permitted = (
            doc["ai_enabled"]
            and doc["visibility"] == "public"
            and row["ai_enabled"]
            and row["visibility"] == "public"
        )
        if qa:
            permitted = (
                permitted
                and row.get("content_processing") == "faithful"
                and row.get("disputed") is False
                and doc["content_origin"] != "local_summary"
            )
            if permitted and (
                row["authority"] != doc["source_authority"]
                or row["content_origin"] != doc["content_origin"]
                or not row["evidence_refs"]
                or max((r["authority"] for r in row["evidence_refs"]), key=ORDER.index)
                != row["authority"]
                or "faq-image:" in row["content"]
            ):
                raise ValueError("invalid_faq_scope")
            for ref in row["evidence_refs"]:
                if permitted:
                    source_row(ref, sources[ref["source_id"]])
                src = sources[ref["source_id"]]
                if (
                    ref["source_id"] not in doc["derived_from"]
                    or ref["authority"] != src["authority"]
                    or src.get("expansion_id") not in (None, row.get("expansion_id"))
                    or (
                        src["kind"] not in ("faq", "ruling", "errata")
                        and not (ref["kind"] == "pdf" and src["kind"] == "rulebook")
                    )
                ):
                    raise ValueError("invalid_faq_evidence")
        refs = [
            approved
            for ref in row["evidence_refs"]
            if (
                approved := _reference(
                    ref,
                    sources,
                    key,
                    allow_summary=doc["content_origin"] == "local_summary"
                    or (
                        qa
                        and permitted
                        and doc["content_origin"] == "local_translation"
                        and sources[ref["source_id"]]["visibility"] == "archive_only"
                    ),
                )
            )
            is not None
        ]
        if qa and permitted and len(refs) != len(row["evidence_refs"]):
            raise ValueError("invalid_faq_evidence")
        eligible = bool(refs and permitted)
        if permitted and not eligible:
            raise ValueError("library_v2_public_rule_missing_eligible_evidence")
        return {
            "edition_id": key,
            "expansion_id": row["expansion_id"],
            "requires_expansion_ids": row["requires_expansion_ids"],
            "ruleset_ids": row["ruleset_ids"],
            "visibility": row["visibility"],
            "enabled": True,
            "ai_enabled": eligible,
            "evidence_refs": refs if eligible else row["evidence_refs"],
        }

    for row in record["chunks"].values():
        doc = docs[row["doc"]]
        kind = row["content_type"]
        plan.rows[m.rule_chunks.name].append(
            {
                **scope(row),
                "chunk_id": row["id"],
                "title": row["title"],
                "section_path": row["section_path"],
                "content": row["content"],
                "kind": {"errata": "erratum"}.get(kind, kind),
                "content_type": kind,
                "source_authority": row["authority"],
                "content_origin": row["content_origin"],
                "language": doc["language"],
                "source_language": doc["source_language"],
                "overrides_chunk_ids": row["overrides_chunk_ids"],
                "search_tags": row["tags"],
                "content_sha256": hashlib.sha256(row["content"].encode()).hexdigest(),
            }
        )
    for row in record["notes"].values():
        values = scope(row)
        values["ai_enabled"] &= len(values["evidence_refs"]) >= (
            2 if row["kind"] in ("diff", "conflict") else 1
        )
        plan.rows[m.rule_notes.name].append(
            {
                **values,
                "note_id": row["id"],
                "kind": row["kind"],
                "summary": row["summary"],
                "detail": row["detail"],
                "chunk_ids": row["chunk_ids"],
            }
        )
    for row in game["glossary"]:
        plan.rows[m.rule_glossary.name].append(
            {
                "edition_id": key,
                "en_term": row["en"],
                "zh_term": row["zh"],
                "aliases": row["aliases"],
                "target_section_id": row.get("section"),
                "expansion_id": row.get("expansion_id"),
            }
        )
    for derivation in plan.rows[m.derivations.name]:
        derivation["resolved_source_id"] = derivation["source_reference"]


def _validate_retire_editions(values):
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > 100:
        raise ValueError("invalid_retire_editions")
    cleaned = [identifier(value) for value in values]
    if len(set(cleaned)) != len(cleaned):
        raise ValueError("duplicate_retire_editions")
    return cleaned


def _load_bundle(plan):
    path = safe_path(plan.source, BUNDLE_FILE)
    if not path.is_file():
        return None
    if path.stat().st_size > MAX_BUNDLE_BYTES:
        raise ValueError("library_v2_compile_budget")
    with path.open("rb") as stream:
        raw = stream.read(MAX_BUNDLE_BYTES + 1)
    if len(raw) > MAX_BUNDLE_BYTES:
        raise ValueError("library_v2_compile_budget")
    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_json_object)
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != BUNDLE_SCHEMA_VERSION
        or data.get("format") != BUNDLE_FORMAT
        or not isinstance(data.get("games"), dict)
        or not data["games"]
    ):
        raise ValueError("invalid_library_v2_bundle")
    retire = _validate_retire_editions(data.get("retire_editions"))
    return data["games"], retire


def _bundle_record(key, entry, hashes):
    if not isinstance(entry, dict):
        raise ValueError("invalid_library_v2_bundle")
    expected = entry.get("files")
    record = entry.get("record")
    if (
        not isinstance(expected, dict)
        or not expected
        or not isinstance(record, dict)
        or not isinstance(record.get("game"), dict)
    ):
        raise ValueError("invalid_library_v2_bundle")
    prefix = f"games/{key}/"
    for rel, digest in expected.items():
        if (
            not isinstance(rel, str)
            or not rel.startswith(prefix)
            or not isinstance(digest, str)
            or len(digest) != SHA256_HEX
            or any(ch not in "0123456789abcdef" for ch in digest)
        ):
            raise ValueError("invalid_library_v2_bundle")
    if hashes != expected:
        raise ValueError("library_v2_bundle_file_mismatch")
    if record["game"].get("schema_version") != 2 or record["game"].get("id") != key:
        raise ValueError("library_v2_identity_mismatch")
    return record


def load_v2(plan, wanted, compiler=None):
    games = safe_path(plan.source, "games")
    bundle_games, bundle_retire = (None, [])
    if not compiler and (plan.source / BUNDLE_FILE).exists():
        bundle_games, bundle_retire = _load_bundle(plan)
    directories = []
    for path in sorted(games.iterdir()):
        if not path.name.startswith(".") and (not wanted or path.name in wanted):
            directory = safe_path(plan.source, f"games/{path.name}")
            if directory.is_dir():
                directories.append(directory)
    missing = wanted.difference(path.name for path in directories)
    if missing:
        plan.errors.append({"code": "unknown_selected_games", "games": sorted(missing)})
    for directory in directories:
        key = directory.name
        prefix = f"games/{key}/"
        try:
            inventory = {
                path.relative_to(plan.source).as_posix()
                for path in _inventory_files(plan, directory, key)
            }
            hashes = {path: plan.file(path) for path in sorted(inventory)}
            if bundle_games is not None:
                if key not in bundle_games:
                    raise ValueError("library_v2_bundle_missing_game")
                record = _bundle_record(key, bundle_games[key], hashes)
            else:
                record = _compile(plan, key, compiler)
            for path, digest in hashes.items():
                if digest != digest_file(safe_path(plan.source, path))[0]:
                    raise ValueError("library_v2_source_changed")
            _records(plan, record, prefix)
            game = record["game"]
            path = prefix + "game.yaml"
            plan.sources.append({"path": path, "sha256": hashes[path], "snapshot": game})
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            plan.errors.append(
                {
                    "game": key,
                    "code": str(error) if isinstance(error, ValueError) else type(error).__name__,
                }
            )
    if bundle_retire:
        incoming_ids = {row["id"] for row in plan.rows[m.editions.name]}
        if incoming_ids.intersection(bundle_retire):
            plan.errors.append({"code": "cannot_retire_incoming_edition"})
        else:
            plan.retire_editions = bundle_retire
    identities = [row["slug"] for row in plan.rows[m.editions.name]]
    resource_ids = [row["id"] for row in plan.rows[m.resources.name]]
    if len(set(identities)) != len(identities) or len(set(resource_ids)) != len(resource_ids):
        plan.errors.append({"code": "duplicate_library_v2_identity"})
    if not identities:
        plan.errors.append({"code": "empty_library_plan"})
    return plan


def compile_v2_bundle(source, output, *, selected=None, compiler=None, retire_editions=None):
    from .catalog_import import LibraryPlan, plan_library

    original_source = Path(source)
    if original_source.is_symlink() or getattr(original_source, "is_junction", lambda: False)():
        raise ValueError("linked_source_root")
    src = original_source.resolve()
    if not src.is_dir() or not (src / "games").is_dir():
        raise ValueError("source_directory_required")

    original_output = Path(output)
    if original_output.is_symlink() or getattr(original_output, "is_junction", lambda: False)():
        raise ValueError("linked_bundle_output")
    dst = original_output.resolve()
    if dst == src or dst.is_relative_to(src) or src.is_relative_to(dst):
        raise ValueError("source_and_bundle_output_must_be_separate")
    if dst.exists():
        if not dst.is_dir() or any(dst.iterdir()):
            raise ValueError("bundle_output_must_be_empty_or_new")

    retire = _validate_retire_editions(list(retire_editions) if retire_editions else None)
    plan = LibraryPlan(src)
    wanted = set(selected or ())
    games_dir = safe_path(src, "games")
    directories = []
    for path in sorted(games_dir.iterdir()):
        if not path.name.startswith(".") and (not wanted or path.name in wanted):
            directory = safe_path(src, f"games/{path.name}")
            if directory.is_dir():
                directories.append(directory)
    missing = wanted.difference(path.name for path in directories)
    if missing:
        raise ValueError("unknown_selected_games:" + ",".join(sorted(missing)))
    if not directories:
        raise ValueError("empty_library_plan")

    compiled_games = {}
    files_to_copy = {}
    for directory in directories:
        key = directory.name
        inventory = sorted(
            path.relative_to(src).as_posix() for path in _inventory_files(plan, directory, key)
        )
        hashes = {rel: digest_file(safe_path(src, rel))[0] for rel in inventory}
        record = _compile(plan, key, compiler)
        for rel, digest in hashes.items():
            if digest != digest_file(safe_path(src, rel))[0]:
                raise ValueError("library_v2_source_changed")
        compiled_games[key] = {"record": record, "files": hashes}
        files_to_copy.update(hashes)

    if set(compiled_games).intersection(retire):
        raise ValueError("cannot_retire_incoming_edition")

    dst.mkdir(parents=True, exist_ok=True)
    for rel, expected_digest in sorted(files_to_copy.items()):
        src_file = safe_path(src, rel)
        dst_file = safe_path(dst, rel)
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        with src_file.open("rb") as incoming, dst_file.open("wb") as outgoing:
            while chunk := incoming.read(1024 * 1024):
                outgoing.write(chunk)
        if digest_file(dst_file)[0] != expected_digest:
            raise ValueError("bundle_copy_integrity_failure")

    bundle = {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "format": BUNDLE_FORMAT,
        "games": compiled_games,
        "retire_editions": retire,
    }
    encoded = json.dumps(bundle, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    if len(encoded) > MAX_BUNDLE_BYTES:
        raise ValueError("library_v2_compile_budget")
    (dst / BUNDLE_FILE).write_bytes(encoded)

    verified = plan_library(dst)
    if verified.errors:
        raise ValueError("bundle_verification_failed:" + json.dumps(verified.errors))
    return {
        **verified.summary(),
        "output": str(dst),
        "bundle_file": str(dst / BUNDLE_FILE),
        "bundle_bytes": len(encoded),
        "games": sorted(compiled_games),
    }
