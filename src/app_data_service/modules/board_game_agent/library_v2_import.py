"""Adapt the trusted v3.9 Skill compiler output to a versioned catalog batch."""

import hashlib
import json
import os
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit

from . import catalog_models as m
from .catalog_import import _inventory_files, _resource, digest_file, safe_path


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


def _reference(ref, sources, key, *, allow_summary=False):
    source = sources[ref["source_id"]]
    enabled = source["status"] == "available"
    web = ref["kind"] in ("web_page", "web_post")
    public_ai = enabled and source["visibility"] == "public" and source["ai_enabled"]
    public_file = public_ai and source["publish_file"]
    if not public_ai and not (web and allow_summary and enabled):
        return None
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
    if public_ai:
        result["source_id"] = source["id"]
    if public_file:
        result["resource_id"] = f"{key}:source:{source['id']}"
        result["file_sha256"] = source["sha256"]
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
        if row["publish_file"]:
            bind(row, row["role"], resource_id)
    for row in docs.values():
        _add_resource(
            plan,
            key,
            prefix,
            row,
            family="rule",
            kind="knowledge",
            publish=row["publish_reader_doc"],
            derived=row["derived_from"],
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
        refs = [
            approved
            for ref in row["evidence_refs"]
            if (
                approved := _reference(
                    ref, sources, key, allow_summary=doc["content_origin"] == "local_summary"
                )
            )
            is not None
        ]
        eligible = bool(refs and row["ai_enabled"] and row["visibility"] == "public")
        if row["ai_enabled"] and row["visibility"] == "public" and not eligible:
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


def load_v2(plan, wanted, compiler=None):
    games = safe_path(plan.source, "games")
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
    identities = [row["slug"] for row in plan.rows[m.editions.name]]
    resource_ids = [row["id"] for row in plan.rows[m.resources.name]]
    if len(set(identities)) != len(identities) or len(set(resource_ids)) != len(resource_ids):
        plan.errors.append({"code": "duplicate_library_v2_identity"})
    if not identities:
        plan.errors.append({"code": "empty_library_plan"})
    return plan
