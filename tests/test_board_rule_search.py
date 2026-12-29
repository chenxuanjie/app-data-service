"""RAG publication, scope and evidence tests against PostgreSQL."""

import json

import pytest
import sqlalchemy as sa
from test_board_catalog import catalog as catalog_fixture
from test_board_catalog import inputs

from app_data_service.modules.board_game_agent import catalog_models as m
from app_data_service.modules.board_game_agent import rule_search
from app_data_service.modules.board_game_agent.catalog_import import plan_library
from app_data_service.modules.board_game_agent.catalog_service import (
    import_library,
    publish_library,
)

CATALOG = "/v1/apps/board_game_agent/catalog"
RULES = "/v1/apps/board_game_agent/rules"


@pytest.fixture(name="catalog")
def isolated_catalog(db):
    return catalog_fixture.__wrapped__(db)


def chunk(
    key,
    refs,
    *,
    expansion=None,
    also=(),
    overrides=(),
    authority="official",
    visibility="public",
    ai=True,
    ruleset="first",
    count=5,
):
    return {
        "edition_id": "first",
        "chunk_id": key,
        "expansion_id": expansion,
        "requires_expansion_ids": [*([expansion] if expansion else []), *also],
        "overrides_chunk_ids": list(overrides),
        "ruleset_ids": [ruleset],
        "section_path": "Setup",
        "title": f"Draw cards {key}",
        "content": f"At setup draw {count} cards.",
        "kind": "rule",
        "content_type": "rule",
        "source_authority": authority,
        "content_origin": "local_summary",
        "language": "en",
        "source_language": "en",
        "visibility": visibility,
        "content_sha256": "0" * 64,
        "search_tags": ["setup", "hand"],
        "evidence_refs": refs,
        "enabled": True,
        "ai_enabled": ai,
    }


def prepare(tmp_path):
    source, store = inputs(tmp_path, ("first", "legacy"))
    plan = plan_library(source, ["first"])
    assert not plan.errors
    # Keep one public PDF downloadable but outside rule AI. Use the approved
    # first-rules resource as the distinct test source for citations.
    file = next(row for row in plan.rows[m.resources.name] if row["id"] == "first-rules")
    ref = {
        "kind": "pdf",
        "authority": "official",
        "source_type": "rulebook",
        "source_id": "manual",
        "resource_id": file["id"],
        "file_sha256": file["file_sha256"],
        "page_start": 1,
        "page_end": 1,
    }
    community = {
        "kind": "web_post",
        "authority": "community",
        "source_type": "ruling",
        "permalink": "https://example.org/discussion/1",
        "author": "Fixture",
    }
    plan.rows[m.rulesets.name].extend(
        [
            {
                "edition_id": "first",
                "ruleset_id": key,
                "label": key.title(),
                "language": "en",
                "aliases": [key + " printing"],
                "is_default": key == "first",
            }
            for key in ("first", "second")
        ]
    )
    plan.rows[m.expansions.name].extend(
        [
            {
                "edition_id": "first",
                "expansion_id": key,
                "kind": "major_expansion",
                "titles": {"zhHans": key, "en": key},
                "aliases": [],
                "requires": ["b"] if key == "dependent" else [],
                "incompatible_with": {"b": ["c"], "c": ["b"]}.get(key, []),
                "incompatibility_refs": {
                    other: [{"scope": "first", "evidence": None}]
                    for other in {"b": ["c"], "c": ["b"]}.get(key, [])
                },
                "status": "missing" if key == "dependent" else "complete",
            }
            for key in ("a", "b", "c", "dependent")
        ]
    )
    plan.rows[m.rule_chunks.name].extend(
        [
            chunk("base", [ref]),
            chunk("other-print", [ref], ruleset="second"),
            chunk("unknown", [ref], ruleset="unknown"),
            chunk(
                "private",
                [{"kind": "web_post", "quote": "private quote"}],
                visibility="archive_only",
            ),
            chunk("disabled-ai", [ref], ai=False),
            chunk("community", [community], authority="community"),
            chunk("a", [ref], expansion="a", overrides=["base"], count=6),
            chunk("b", [ref], expansion="b", overrides=["base"], count=7),
            chunk(
                "combined", [ref], expansion="a", also=["b"], overrides=["a", "b", "base"], count=8
            ),
        ]
    )
    plan.rows[m.rule_notes.name].append(
        {
            "edition_id": "first",
            "note_id": "community-note",
            "expansion_id": None,
            "requires_expansion_ids": [],
            "kind": "conflict",
            "ruleset_ids": ["first"],
            "summary": "opinion",
            "detail": "private opinion in strict mode",
            "chunk_ids": ["base"],
            "evidence_refs": [ref, community],
            "visibility": "public",
            "enabled": True,
            "ai_enabled": True,
        }
    )
    return source, store, plan


def publish(db, plan, store):
    draft = import_library(db.migrator, plan, store)
    return publish_library(db.migrator, draft["batch_id"], store)["revision"]


def test_rule_permissions_expansions_and_pin(db, catalog, tmp_path):
    source, store, plan = prepare(tmp_path)
    publish(db, plan_library(source, ["legacy"]), store)
    before = publish(db, plan, store)
    client = catalog(store)
    url = CATALOG + "/resources/first-pdf/content"
    assert client.get(url).status_code == 200
    assert client.post(RULES + "/toc", json={"edition_id": "legacy"}).status_code == 404
    bad = client.post(RULES + "/toc", json={"edition_id": "first", "ruleset_id": "third"})
    assert bad.status_code == 422 and bad.json()["detail"]["code"] == "ruleset_unavailable"
    assert rule_search.check_ruleset_unavailable(db.runtime, "first", "third") == {
        "ruleset_id": "third"
    }
    assert rule_search.check_ruleset_unavailable(db.runtime, "first", "first") is None
    assert rule_search.check_ruleset_unavailable(db.runtime, "missing", "third") is None
    bad_exp = client.post(
        RULES + "/toc",
        json={"edition_id": "first", "intent": "inquiry", "query_expansion_ids": ["nope"]},
    )
    assert bad_exp.status_code == 422
    assert bad_exp.json()["detail"]["code"] == "expansion_unavailable"
    assert set(bad_exp.json()["detail"]["available_expansion_ids"]) == {"a", "b", "c", "dependent"}
    bad_intent = client.post(RULES + "/toc", json={"edition_id": "first", "intent": "inquiry"})
    assert bad_intent.status_code == 422
    assert bad_intent.json()["detail"]["code"] == "expansion_intent_requires_selection"
    assert set(bad_intent.json()["detail"]["available_expansion_ids"]) == {
        "a",
        "b",
        "c",
        "dependent",
    }

    options = {"edition_id": "first", "publication_revision": before}
    toc = client.post(RULES + "/toc", json=options).json()
    assert {row["chunk_id"] for row in toc["sections"]} == {"base", "unknown"}

    def sections(ids, **scope):
        response = client.post(RULES + "/sections", json={**options, **scope, "section_ids": ids})
        assert response.status_code == 200, response.text
        return response.json()

    def ids(output):
        return {row["chunkId"] for row in output["official_matches"]}

    base = sections(["base", "private", "community", "disabled-ai", "combined"])
    assert ids(base) == {"base"}
    assert not base["related_notes"]
    combined = sections(["base"], enabled_expansion_ids=["b", "a"])
    assert ids(combined) == {"base", "a", "b", "combined"}
    assert not combined["potential_conflicts"]
    assert ids(sections(["base"], enabled_expansion_ids=["a"])) == {"base", "a"}
    assert ids(sections(["base"], intent="inquiry", query_expansion_ids=["b"])) == {"base", "b"}
    assert ids(
        sections(
            ["base"],
            intent="exclude",
            enabled_expansion_ids=["a", "b"],
            excluded_expansion_ids=["a"],
        )
    ) == {"base", "b"}
    compared = sections(["base"], intent="compare", query_expansion_ids=["a", "b"])
    assert {row["group"] for row in compared["official_matches"]} == {
        "first/base",
        "first/a",
        "first/b",
    }
    companion = sections(["base"], enabled_expansion_ids=["dependent"])
    assert companion["groups"][0]["expansion_ids"] == ["b", "dependent"]
    assert companion["scope_issues"][0]["code"] == "expansion_coverage_gap"
    denied = client.post(
        RULES + "/toc",
        json={
            **options,
            "enabled_expansion_ids": ["b", "c"],
        },
    )
    assert denied.json()["detail"]["code"] == "incompatible_expansions"
    broad = sections(["community", "base"], answer_mode="library_all")
    assert len(broad["community_matches"]) == 1 and len(broad["related_notes"]) == 1
    assert "quote" not in json.dumps(broad)
    assert all(c["sourceId"] != "first-pdf" for c in broad["citations"] if "sourceId" in c)

    found = client.post(RULES + "/search", json={**options, "query": "setup draw cards"})
    assert found.status_code == 200 and ids(found.json()) == {"base", "unknown"}
    pin_url = base["citations"][0]["url"]
    assert client.get(pin_url).status_code == 200
    assert (
        client.get(
            pin_url.replace(f"publication_revision={before}", "publication_revision=0")
        ).status_code
        == 404
    )

    plan.rows[m.rule_chunks.name] = [
        row for row in reversed(plan.rows[m.rule_chunks.name]) if row["chunk_id"] != "combined"
    ]
    plan.rows[m.rule_chunks.name][-1]["content"] = "At setup draw 9 cards."
    after = publish(db, plan, store)
    assert after > before
    assert sections(["base"])["official_matches"][0]["content"] == "At setup draw 5 cards."
    fresh = rule_search.read_sections(
        db.runtime,
        rule_search.RuleQuery(edition_id="first", enabled_expansion_ids=["a", "b"]),
        ["base"],
    )
    assert fresh["revision"] == after
    assert fresh["official_matches"][0]["content"] == "At setup draw 9 cards."
    assert fresh["potential_conflicts"][0]["candidateChunkIds"] == ["a", "b"]

    with db.runtime.begin() as connection:
        connection.exec_driver_sql("SELECT set_config('app.app_id','board_game_agent',true)")
        stored = set(connection.scalars(sa.select(m.rule_chunks.c.chunk_id)))
    assert "private" not in stored and "disabled-ai" not in stored

    scope = {"edition_id": "first", "publication_revision": before}
    assert rule_search.revalidate_citations(db.runtime, scope, base["citations"])
    resource = next(row for row in plan.rows[m.resources.name] if row["id"] == "first-rules")
    resource["ai_enabled"] = False
    publish(db, plan, store)
    assert not rule_search.revalidate_citations(db.runtime, scope, base["citations"])
    assert client.get(pin_url).status_code == 200
    assert not sections(["base"])["official_matches"]


def test_v2_resources_keep_their_expansion_scope(db, catalog, tmp_path, monkeypatch):
    from hashlib import sha256

    from app_data_service.modules.board_game_agent import library_v2_import

    source = tmp_path / "source"
    game_root = source / "games" / "sample"
    game_root.mkdir(parents=True)
    (game_root / "game.yaml").write_text("synthetic compiler fixture", encoding="utf-8")
    store = tmp_path / "store"
    store.mkdir()
    raw, media = [], []
    for scope in (None, "a", "b"):
        key = scope or "base"
        subdir = f"expansions/{scope}/" if scope else ""
        for kind, name in (("rulebook", "manual.pdf"), ("image", "box.jpg")):
            file = f"raw/{subdir}{name}"
            blob = f"fixture {key}/{name}".encode()
            path = game_root / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(blob)
            raw.append(
                {
                    "id": f"{key}-{kind}",
                    "file": file,
                    "kind": kind,
                    "authority": "official",
                    "language": "en",
                    "status": "available",
                    "sha256": sha256(blob).hexdigest(),
                    "visibility": "public" if kind == "rulebook" else "archive_only",
                    "publish_file": kind == "rulebook",
                    "ai_enabled": False,
                    "expansion_id": scope,
                }
            )
        for role in ("cover", "gallery"):
            file = f"media/{subdir}{role}.webp"
            path = game_root / file
            path.parent.mkdir(parents=True, exist_ok=True)
            blob = f"fixture {key}/{role}".encode()
            path.write_bytes(blob)
            media.append(
                {
                    "id": f"{key}-{role}",
                    "file": file,
                    "role": role,
                    "expansion_id": scope,
                    "derived_from": f"{key}-image",
                    "sha256": sha256(blob).hexdigest(),
                    "width": 120,
                    "height": 60,
                    "priority": 0,
                    "visibility": "public",
                    "publish_file": True,
                }
            )
    titles = {"en": "Fixture", "zhHans": "测试"}
    game = {
        "schema_version": 2,
        "id": "sample",
        "slug": "sample",
        "edition_code": "2026",
        "titles": titles,
        "display": {
            "enabled": True,
            "sort_order": 1,
            "card_accent": "0xFF225588",
            "score": "",
            "supported_players": [2],
            "recommended_player": 2,
            "categories": ["family"],
            "locales": {
                "en": {key: "" for key in m.TEXT_FIELDS} | {key: [] for key in m.LIST_FIELDS},
            },
        },
        "sources": raw,
        "media": media,
        "rule_docs": [],
        "glossary": [],
        "rulesets": [],
        "expansions": [
            {
                "id": key,
                "kind": "major_expansion",
                "titles": titles,
                "aliases": [],
                "compatible_rulesets": "all",
                "requires": [],
                "status": "cataloged_only",
            }
            for key in ("a", "b")
        ],
    }
    monkeypatch.setattr(
        library_v2_import,
        "_compile",
        lambda *_: {
            "game": game,
            "chunks": {},
            "notes": {},
            "expansion_relations": {key: {"incompatible": {}} for key in ("a", "b")},
        },
    )
    plan = plan_library(source)
    assert not plan.errors, plan.errors
    publish(db, plan, store)
    client = catalog(store)
    response = client.get(CATALOG + "/editions/sample")
    assert response.status_code == 200, response.text
    edition = response.json()["edition"]
    assert {row["resource_id"] for row in edition["bindings"]} == {
        "sample:media:base-cover",
        "sample:media:base-gallery",
        "sample:source:base-rulebook",
    }
    for expansion in edition["expansions"]:
        key = expansion["expansion_id"]
        assert set(expansion["resources"]) == {
            f"sample:media:{key}-cover",
            f"sample:media:{key}-gallery",
            f"sample:source:{key}-rulebook",
        }
    for resource in edition["resources"]:
        assert client.get(resource["content_url"]).status_code == 200
        assert not resource["derived_from"]


def test_rule_tools_resolve_postgres_printing_aliases_with_bound_edition(db, tmp_path):
    import asyncio

    from app_data_service.modules.board_game_agent import rule_agent

    _, store, plan = prepare(tmp_path)
    publish(db, plan, store)
    tools = {item.name: item for item in rule_agent.create_rule_tools(db.runtime)}

    async def scenario():
        turn = {
            "options": {
                "edition_id": "first",
                "ruleset_id": "first",
                "answer_mode": "official_only",
            },
            "question": "first printing setup",
            "evidence_namespace": "pg",
        }
        token = rule_agent.run_rules.set(turn)
        try:
            toc = await tools["get_rule_toc"].ainvoke({"ruleset_id": "first printing"})
            assert toc["status"] == "succeeded"
            assert {row["chunk_id"] for row in toc["data"]["sections"]} == {"base", "unknown"}

            found = await tools["search_game_rules"].ainvoke(
                {"query": "setup draw cards", "ruleset_ids": ["first printing"]}
            )
            assert found["status"] == "succeeded"
            assert {row["chunkId"] for row in found["data"]["official_matches"]} == {
                "base",
                "unknown",
            }

            denied = await tools["search_game_rules"].ainvoke(
                {"query": "setup", "ruleset_ids": ["second printing"]}
            )
            assert denied["code"] == "rule_scope_already_pinned"
        finally:
            rule_agent.run_rules.reset(token)

    asyncio.run(scenario())


def test_precompiled_v2_bundle_imports_without_compiler_and_retires_legacy_edition(
    db, tmp_path, catalog, monkeypatch
):
    import hashlib

    from app_data_service.modules.board_game_agent import catalog_startup, library_v2_import

    # 1. Seed legacy catalog with underscore edition_id "modern_art" and a kept legacy game.
    legacy_root = tmp_path / "legacy"
    legacy_root.mkdir()
    legacy_src, store = inputs(legacy_root, ("modern_art", "legacy_keep"))
    legacy_plan = plan_library(legacy_src)
    assert not legacy_plan.errors, legacy_plan.errors
    prev_revision = publish(db, legacy_plan, store)

    # 2. Prepare a v3.9 source for hyphenated "modern-art" sharing slug "modern_art".
    v2_src = tmp_path / "v2_source"
    game_dir = v2_src / "games/modern-art"
    (game_dir / "raw").mkdir(parents=True)
    (game_dir / "media").mkdir(parents=True)
    (game_dir / "rules").mkdir(parents=True)
    (game_dir / "game.yaml").write_text("schema_version: 2\nid: modern-art\n", encoding="utf-8")
    pdf_bytes = b"%PDF-1.4\nmodern art rules\n"
    cover_bytes = b"RIFFwebp"
    rule_md = b"# Double Auction\nNew auctioneer keeps proceeds.\n"
    (game_dir / "raw/rules.pdf").write_bytes(pdf_bytes)
    (game_dir / "media/cover.webp").write_bytes(cover_bytes)
    (game_dir / "rules/en.md").write_bytes(rule_md)

    pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
    cover_sha = hashlib.sha256(cover_bytes).hexdigest()
    locale = {
        "title": "现代艺术",
        "subtitle": "",
        "edition_label": "CMON 2017",
        "score_count_label": "",
        "release_year": "2017",
        "category_line": "",
        "learning_difficulty": "",
        "per_player_time": "",
        "setup_time": "",
        "language_requirement": "",
        "hero_tagline": "",
        "summary": "Auction board game",
        "mentor_pitch": "",
        "play_time": "",
        "player_count": "3-5",
        "complexity": "",
        "assistant_intro": "",
        "aliases": [],
        "designers": [],
        "publishers": [],
        "keywords": [],
        "local_aliases": [],
        "local_designers": [],
        "local_publishers": [],
        "local_keywords": [],
        "rank_badges": [],
        "round_flow": [],
        "assistant_skills": [],
        "quick_prompts": [],
    }
    compiled_record = {
        "game": {
            "schema_version": 2,
            "id": "modern-art",
            "slug": "modern_art",
            "edition_code": "cmon-2017",
            "titles": {"en": "Modern Art", "zhHans": "现代艺术"},
            "display": {
                "enabled": True,
                "sort_order": 150,
                "card_accent": "0xFFB33A2A",
                "score": "7.5",
                "supported_players": [3, 4, 5],
                "recommended_player": 4,
                "categories": ["strategy"],
                "locales": {"zhHans": locale},
            },
            "sources": [
                {
                    "id": "cmon-pdf",
                    "file": "raw/rules.pdf",
                    "kind": "rulebook",
                    "authority": "official",
                    "language": "en",
                    "status": "available",
                    "sha256": pdf_sha,
                    "visibility": "public",
                    "publish_file": True,
                    "ai_enabled": True,
                }
            ],
            "media": [
                {
                    "id": "base-cover",
                    "file": "media/cover.webp",
                    "role": "cover",
                    "derived_from": "cmon-pdf",
                    "priority": 0,
                    "width": 640,
                    "height": 640,
                    "sha256": cover_sha,
                    "visibility": "public",
                    "publish_file": True,
                }
            ],
            "rule_docs": [
                {
                    "id": "zh-rules",
                    "file": "rules/en.md",
                    "ruleset_ids": ["en-2017"],
                    "language": "zh-Hans",
                    "source_language": "en",
                    "source_authority": "official",
                    "content_origin": "local_translation",
                    "content_type": "rule",
                    "derived_from": ["cmon-pdf"],
                    "visibility": "public",
                    "publish_reader_doc": False,
                    "ai_enabled": True,
                }
            ],
            "rulesets": [
                {
                    "id": "en-2017",
                    "label": "CMON 2017",
                    "language": "en",
                    "default": True,
                    "aliases": ["2017"],
                    "source_id": "cmon-pdf",
                }
            ],
            "glossary": [],
            "expansions": [],
        },
        "chunks": {
            "auction.double": {
                "id": "auction.double",
                "doc": "zh-rules",
                "expansion_id": None,
                "requires_expansion_ids": [],
                "ruleset_ids": ["en-2017"],
                "section_path": "Auctions > Double Auction",
                "title": "Double Auction",
                "content": "The new auctioneer keeps all proceeds from the double auction.",
                "content_type": "rule",
                "authority": "official",
                "content_origin": "local_translation",
                "visibility": "public",
                "ai_enabled": True,
                "overrides_chunk_ids": [],
                "tags": ["double auction", "proceeds"],
                "evidence_refs": [
                    {
                        "kind": "pdf",
                        "authority": "official",
                        "source_id": "cmon-pdf",
                        "ruleset_id": "en-2017",
                        "page_start": 3,
                        "page_end": 3,
                    }
                ],
            }
        },
        "notes": {},
        "expansion_relations": {},
    }

    monkeypatch.setattr(library_v2_import, "_compile", lambda *_: compiled_record)
    bundle_dir = tmp_path / "nas_bundle"
    compiled = library_v2_import.compile_v2_bundle(
        v2_src, bundle_dir, selected=["modern-art"], retire_editions=["modern_art"]
    )
    assert compiled["ready"] is True
    assert compiled["retire_editions"] == ["modern_art"]
    assert compiled["games"] == ["modern-art"]

    # 3. Disable compiler completely to prove zero-dependency NAS import from bundle.json.
    monkeypatch.delenv("BOARD_LIBRARY_COMPILER", raising=False)
    monkeypatch.setattr(
        library_v2_import,
        "_compile",
        lambda *_: (_ for _ in ()).throw(AssertionError("compiler must not run for bundle")),
    )

    # Tampered file must fail verification.
    rule_copy = bundle_dir / "games/modern-art/rules/en.md"
    rule_copy.write_bytes(rule_md + b"tampered")
    tampered_plan = plan_library(bundle_dir)
    assert any(err["code"] == "library_v2_bundle_file_mismatch" for err in tampered_plan.errors)
    rule_copy.write_bytes(rule_md)

    # 4. Run one-shot auto import without import_id (bundle.json defaults to auto hash mode).
    outcome = catalog_startup.run_import(db.migrator, bundle_dir, store, log=lambda *_, **__: None)
    assert outcome["status"] == "completed"
    assert outcome["import_id"].startswith("auto-")
    assert outcome["retired_editions"] == ["modern_art"]
    new_revision = outcome["revision"]
    assert new_revision > prev_revision

    # Unchanged bundle rerun skips automatically as already_up_to_date without changing any ID.
    repeat = catalog_startup.run_import(db.migrator, bundle_dir, store, log=lambda *_, **__: None)
    assert repeat["status"] == "already_up_to_date"
    assert repeat["revision"] == new_revision

    # 5. Verify catalog, changes feed, and live rule search.
    client = catalog(store)
    listing = client.get(CATALOG).json()
    listed_ids = {item["id"] for item in listing["items"]}
    assert "modern-art" in listed_ids
    assert "legacy_keep" in listed_ids
    assert "modern_art" not in listed_ids

    changes = client.get(f"{CATALOG}/changes?after={prev_revision}").json()["items"]
    assert {"edition_id": "modern_art", "kind": "unpublish"} in [
        {"edition_id": c["edition_id"], "kind": c["kind"]} for c in changes
    ]
    assert {"edition_id": "modern-art", "kind": "upsert"} in [
        {"edition_id": c["edition_id"], "kind": c["kind"]} for c in changes
    ]

    found = rule_search.search(
        db.runtime,
        rule_search.RuleQuery(
            edition_id="modern-art",
            answer_mode="official_only",
            publication_revision=new_revision,
        ),
        "double auction proceeds",
    )
    assert [row["chunkId"] for row in found["official_matches"]] == ["auction.double"]
    assert found["citations"][0]["page"] == 3

    # 6. Updated bundle auto-migrates on next invocation without touching import_id;
    # rolling back to the original bundle also auto-migrates cleanly.
    updated_record = json.loads(json.dumps(compiled_record))
    updated_record["chunks"]["auction.double"]["content"] = (
        "The new auctioneer keeps proceeds, or splits with the optional variant."
    )
    monkeypatch.setattr(library_v2_import, "_compile", lambda *_: updated_record)
    bundle_v2 = tmp_path / "nas_bundle_v2"
    library_v2_import.compile_v2_bundle(v2_src, bundle_v2, selected=["modern-art"])
    monkeypatch.setattr(
        library_v2_import,
        "_compile",
        lambda *_: (_ for _ in ()).throw(AssertionError("compiler must not run for bundle")),
    )
    migrated = catalog_startup.run_import(db.migrator, bundle_v2, store, log=lambda *_, **__: None)
    assert migrated["status"] == "completed"
    assert migrated["revision"] > new_revision

    rolled_back = catalog_startup.run_import(
        db.migrator, bundle_dir, store, log=lambda *_, **__: None
    )
    assert rolled_back["status"] == "completed"
    assert rolled_back["revision"] > migrated["revision"]


def test_publish_library_retire_editions_guards(db, tmp_path):
    retire_root = tmp_path / "retire_guards"
    retire_root.mkdir()
    src, store = inputs(retire_root, ("old_a", "old_b"))
    initial = plan_library(src)
    publish(db, initial, store)

    # Cannot retire an edition that is also being published in the same batch.
    draft_a = import_library(db.migrator, plan_library(src, ["old_a"]), store)
    with pytest.raises(ValueError, match="cannot_retire_incoming_edition"):
        publish_library(db.migrator, draft_a["batch_id"], store, retire_editions=["old_a"])

    # Stale retirement must fail if the retired edition changed after draft creation.
    (src / "assets/games/old_b/docs/rules.md").write_text("updated b", encoding="utf-8")
    draft_for_a = import_library(db.migrator, plan_library(src, ["old_a"]), store)
    updated_b = import_library(db.migrator, plan_library(src, ["old_b"]), store)
    publish_library(db.migrator, updated_b["batch_id"], store)
    with pytest.raises(ValueError, match="library_draft_conflict_reimport_required"):
        publish_library(db.migrator, draft_for_a["batch_id"], store, retire_editions=["old_b"])


@pytest.mark.parametrize("kind", ["web_page", "web_post"])
def test_archive_web_citation_keeps_identity_without_exposing_file(kind):
    from app_data_service.modules.board_game_agent.library_v2_import import _reference

    source = dict(
        id="official-faq",
        kind="faq",
        status="available",
        visibility="archive_only",
        ai_enabled=False,
        publish_file=False,
        sha256="a" * 64,
        file="raw/official-faq.html",
    )
    sources = {source["id"]: source}
    ref = dict(
        kind=kind,
        source_id=source["id"],
        authority="official",
        permalink="https://example.org/faq",
        quote="archived text",
    )
    assert _reference(ref, sources, "duel") is None
    assert _reference(ref, sources, "duel", allow_summary=True) == {
        "source_id": "official-faq",
        "source_type": "faq",
        "kind": kind,
        "authority": "official",
        "permalink": ref["permalink"],
    }
    for override in ({"permalink": "file:///raw/faq"}, {"kind": "pdf"}):
        assert _reference(ref | override, sources, "duel", allow_summary=True) is None
    source["status"] = "missing"
    assert _reference(ref, sources, "duel", allow_summary=True) is None


def test_v2_reference_validates_pdf_rects_and_anchor_text():
    from app_data_service.modules.board_game_agent.library_v2_import import _reference

    sources = {
        "pub-pdf": {
            "id": "pub-pdf",
            "kind": "rulebook",
            "status": "available",
            "visibility": "public",
            "ai_enabled": True,
            "publish_file": True,
            "sha256": "a" * 64,
        },
        "hidden-pdf": {
            "id": "hidden-pdf",
            "kind": "rulebook",
            "status": "available",
            "visibility": "public",
            "ai_enabled": True,
            "publish_file": False,
            "sha256": "b" * 64,
        },
        "web-src": {
            "id": "web-src",
            "kind": "ruling",
            "status": "available",
            "visibility": "public",
            "ai_enabled": True,
            "publish_file": False,
            "sha256": "c" * 64,
        },
    }
    base_ref = {
        "kind": "pdf",
        "authority": "official",
        "source_id": "pub-pdf",
        "ruleset_id": "en",
        "page_start": 2,
        "page_end": 4,
    }
    valid = _reference(
        {
            **base_ref,
            "rects": [
                {"page": 2, "x0": 0, "y0": 0.1, "x1": 1, "y1": 0.5},
                {"page": 4, "x0": 0.2, "y0": 0.3, "x1": 0.8, "y1": 0.9},
            ],
            "anchor_text": "  Draw two cards.  ",
        },
        sources,
        "cabo",
    )
    assert valid["rects"] == [
        {"page": 2, "x0": 0.0, "y0": 0.1, "x1": 1.0, "y1": 0.5},
        {"page": 4, "x0": 0.2, "y0": 0.3, "x1": 0.8, "y1": 0.9},
    ]
    assert all(
        type(rect[axis]) is float for rect in valid["rects"] for axis in ("x0", "y0", "x1", "y1")
    )
    assert valid["anchor_text"] == "Draw two cards."

    good_rect = {"page": 2, "x0": 0.1, "y0": 0.1, "x1": 0.5, "y1": 0.5}
    assert len(_reference({**base_ref, "rects": [good_rect] * 12}, sources, "cabo")["rects"]) == 12
    assert (
        _reference({**base_ref, "anchor_text": " " + "x" * 160 + " "}, sources, "cabo")[
            "anchor_text"
        ]
        == "x" * 160
    )

    invalid_rects = [
        None,
        "not-a-list",
        [],
        [good_rect] * 13,
        ["not-a-dict"],
        {k: v for k, v in good_rect.items() if k != "y1"},
        {**good_rect, "extra": 1},
        {**good_rect, "page": 1},
        {**good_rect, "page": 5},
        {**good_rect, "page": True},
        {**good_rect, "page": 2.0},
        {**good_rect, "x0": True},
        {**good_rect, "x0": float("nan")},
        {**good_rect, "x1": float("inf")},
        {**good_rect, "y0": float("-inf")},
        {**good_rect, "x0": -0.01},
        {**good_rect, "x1": 1.01},
        {**good_rect, "x0": 0.5, "x1": 0.5},
        {**good_rect, "x0": 0.6, "x1": 0.5},
        {**good_rect, "y0": 0.5, "y1": 0.5},
        {**good_rect, "y0": 0.6, "y1": 0.5},
    ]
    for bad in invalid_rects:
        payload = bad if not isinstance(bad, dict) else [bad]
        with pytest.raises(ValueError, match="library_v2_invalid_evidence_rects"):
            _reference({**base_ref, "rects": payload}, sources, "cabo")

    with pytest.raises(ValueError, match="library_v2_invalid_evidence_rects"):
        _reference(
            {k: v for k, v in base_ref.items() if k != "page_end"} | {"rects": [good_rect]},
            sources,
            "cabo",
        )

    for bad_anchor in (None, 123, "", "   ", "x" * 161):
        with pytest.raises(ValueError, match="library_v2_invalid_evidence_anchor_text"):
            _reference({**base_ref, "anchor_text": bad_anchor}, sources, "cabo")

    with pytest.raises(ValueError, match="library_v2_invalid_evidence_locator"):
        _reference({**base_ref, "source_id": "hidden-pdf", "rects": [good_rect]}, sources, "cabo")

    with pytest.raises(ValueError, match="library_v2_invalid_evidence_locator"):
        _reference(
            {
                "kind": "web_post",
                "authority": "community",
                "source_id": "web-src",
                "permalink": "https://example.org/p/1",
                "anchor_text": "hello",
            },
            sources,
            "cabo",
        )


def test_rule_search_cite_emits_and_symmetrically_dedups_pdf_locators():
    group = rule_search.Group("en/ruling", "en", "EN", (), False, ())
    base_ref = {
        "kind": "pdf",
        "authority": "official",
        "source_type": "rulebook",
        "source_id": "manual",
        "resource_id": "g:source:manual",
        "file_sha256": "a" * 64,
        "page_start": 3,
        "page_end": 3,
    }
    rect_a = [{"page": 3, "x0": 0.1, "y0": 0.1, "x1": 0.9, "y1": 0.2}]
    rect_b = [{"page": 3, "x0": 0.1, "y0": 0.5, "x1": 0.9, "y1": 0.6}]

    def make_row(refs):
        return {
            "expansion_id": None,
            "ruleset_ids": ["en"],
            "title": "Setup",
            "content_origin": "local_summary",
            "language": "en",
            "source_language": "en",
            "section_path": "Setup",
            "evidence_refs": refs,
        }

    resources = {"g:source:manual": {"id": "g:source:manual", "ai_enabled": True}}

    # With locator first, then without locator -> must stay distinct (symmetric dedup).
    result = {"revision": 9, "citations": []}
    ids_with = rule_search._cite(
        result,
        make_row([{**base_ref, "rects": rect_a, "anchor_text": "Draw"}]),
        group,
        {},
        resources,
    )
    ids_same = rule_search._cite(
        result,
        make_row([{**base_ref, "rects": [dict(rect_a[0])], "anchor_text": "Draw"}]),
        group,
        {},
        resources,
    )
    ids_plain = rule_search._cite(result, make_row([base_ref]), group, {}, resources)
    ids_other = rule_search._cite(
        result, make_row([{**base_ref, "rects": rect_b}]), group, {}, resources
    )
    assert ids_with == ids_same == ["E01"]
    assert ids_plain == ["E02"]
    assert ids_other == ["E03"]
    assert result["citations"][0]["rects"] == rect_a
    assert result["citations"][0]["anchorText"] == "Draw"
    assert "rects" not in result["citations"][1]
    assert "anchorText" not in result["citations"][1]
    assert result["citations"][2]["rects"] == rect_b

    # Reverse order (plain first, then with locator) -> also distinct.
    rev = {"revision": 9, "citations": []}
    assert rule_search._cite(rev, make_row([base_ref]), group, {}, resources) == ["E01"]
    assert rule_search._cite(
        rev, make_row([{**base_ref, "rects": rect_a}]), group, {}, resources
    ) == ["E02"]


def test_faq_markdown_stays_archived_even_with_reader_permission(tmp_path):
    import hashlib

    from app_data_service.modules.board_game_agent import (
        catalog_import,
        library_v2_import,
    )
    from app_data_service.modules.board_game_agent import (
        catalog_models as m,
    )

    root = tmp_path / "games" / "ek"
    (root / "raw").mkdir(parents=True)
    (root / "rules").mkdir(parents=True)
    pdf = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
    faq_md = b"# FAQ\n\n## Q1\nA1\n"
    rule_md = b"# Rules\n\n## R1\nBody\n"
    (root / "raw" / "manual.pdf").write_bytes(pdf)
    (root / "rules" / "faq.md").write_bytes(faq_md)
    (root / "rules" / "rules.md").write_bytes(rule_md)

    def make_record(*, publish_faq: bool):
        return {
            "game": {
                "id": "ek",
                "slug": "exploding_kittens",
                "edition_code": "orig",
                "titles": {"zhHans": "炸弹猫咪", "en": "Exploding Kittens"},
                "display": {
                    "enabled": True,
                    "sort_order": 1,
                    "card_accent": "0xFF112233",
                    "score": "7.0",
                    "supported_players": [2, 5],
                    "recommended_player": 4,
                    "categories": ["party"],
                    "locales": {"zhHans": {"title": "炸弹猫咪"}, "en": {"title": "EK"}},
                },
                "sources": [
                    {
                        "id": "en-2025",
                        "file": "raw/manual.pdf",
                        "kind": "rulebook",
                        "authority": "official",
                        "language": "en",
                        "status": "available",
                        "sha256": hashlib.sha256(pdf).hexdigest(),
                        "visibility": "public",
                        "publish_file": True,
                        "ai_enabled": True,
                    }
                ],
                "media": [],
                "rule_docs": [
                    {
                        "id": "rules-en",
                        "file": "rules/rules.md",
                        "ruleset_ids": ["en-2025"],
                        "language": "zh-Hans",
                        "source_language": "en",
                        "source_authority": "official",
                        "content_origin": "local_translation",
                        "content_type": "rule",
                        "derived_from": ["en-2025"],
                        "visibility": "public",
                        "publish_reader_doc": False,
                        "ai_enabled": True,
                    },
                    {
                        "id": "official-faq",
                        "file": "rules/faq.md",
                        "ruleset_ids": ["unknown"],
                        "language": "zh-Hans",
                        "source_language": "en",
                        "source_authority": "official",
                        "content_origin": "local_summary",
                        "content_type": "faq",
                        "derived_from": ["en-2025"],
                        "visibility": "public",
                        "publish_reader_doc": publish_faq,
                        "ai_enabled": True,
                    },
                ],
                "rulesets": [
                    {
                        "id": "en-2025",
                        "label": "EN 2025",
                        "language": "en",
                        "default": True,
                        "aliases": [],
                        "source_id": "en-2025",
                    }
                ],
                "glossary": [],
                "expansions": [],
            },
            "chunks": {},
            "notes": {},
            "alerts": [],
            "expansion_relations": {},
        }

    plan_pub = catalog_import.LibraryPlan(tmp_path)
    library_v2_import._records(plan_pub, make_record(publish_faq=True), "games/ek/")
    by_id = {row["id"]: row for row in plan_pub.rows[m.resources.name]}
    assert by_id["ek:rule:official-faq"]["document_type"] == "faq"
    assert by_id["ek:rule:official-faq"]["visibility"] == "archive"
    assert by_id["ek:rule:rules-en"]["document_type"] == "knowledge"
    assert by_id["ek:rule:rules-en"]["visibility"] == "archive"
    assert not any(b["kind"] == "faq" for b in plan_pub.rows[m.bindings.name])
    plan_priv = catalog_import.LibraryPlan(tmp_path)
    library_v2_import._records(plan_priv, make_record(publish_faq=False), "games/ek/")
    by_id_priv = {row["id"]: row for row in plan_priv.rows[m.resources.name]}
    assert by_id_priv["ek:rule:official-faq"]["document_type"] == "faq"
    assert by_id_priv["ek:rule:official-faq"]["visibility"] == "archive"
    assert not any(b["kind"] == "faq" for b in plan_priv.rows[m.bindings.name])


def test_unique_expansion_names():
    rows = [
        {
            "expansion_id": "blue-moon",
            "titles": {"en": "Blue Moon", "zhHans": "蓝月"},
            "aliases": ["月亮", "共同"],
        },
        {"expansion_id": "art", "titles": {"en": "Art", "zhHans": "蓝月之城"}, "aliases": ["共同"]},
    ]
    match = rule_search._named_expansion
    assert match("BLUE_MOON", rows) == "blue-moon"
    assert match("蓝月之城", rows) == "art"
    assert match("start", rows) is None
    assert match("共同", rows) is None
    assert match("月亮和 Art", rows) is None


def test_question_scope_rollout():
    assert rule_search.QUESTION_SCOPE_EDITIONS == {
        "splendor",
        "7-wonders-duel",
        "seven-wonders-duel",
    }
    assert not rule_search.question_filters(object(), "splendor-duel", 1, "只按基础版", ["a"], {})


def test_agent_pins_player_selection_despite_named_inquiry(db, tmp_path, monkeypatch):
    monkeypatch.setattr(rule_search, "QUESTION_SCOPE_EDITIONS", {"first"})
    import asyncio

    from app_data_service.modules.board_game_agent import rule_agent

    _, store, plan = prepare(tmp_path)
    row = next(x for x in plan.rows[m.expansions.name] if x["expansion_id"] == "a")
    row.update(titles={"zhHans": "蓝月", "en": "Blue Moon"}, aliases=["月亮"])
    revision = publish(db, plan, store)
    tools = {item.name: item for item in rule_agent.create_rule_tools(db.runtime)}

    def resolve(text, enabled=(), **filters):
        return rule_search.question_filters(db.runtime, "first", revision, text, enabled, filters)

    assert resolve("What if I add Blue Moon?")["query_expansion_ids"] == ["a"]
    assert not resolve("不加蓝月时如何获胜？")
    assert resolve("蓝月与基础规则有什么不同？")["intent"] == "compare"
    assert resolve("只按基础版怎么玩？", ["a", "b"])["excluded_expansion_ids"] == ["a", "b"]
    assert resolve("不算蓝月时规则是什么？", ["a", "b"])["excluded_expansion_ids"] == ["a"]
    assert not resolve("蓝月怎么玩？", ["a"])
    assert not resolve("蓝月里可以不用支付金币吗？", ["a"])
    assert not resolve("蓝月的效果不加分吗？", ["a"])
    assert not resolve("Can I use Blue Moon without paying?", ["a"])
    assert resolve("How to play without the Blue Moon?", ["a"])["excluded_expansion_ids"] == ["a"]
    assert resolve("不启用《蓝月》怎么玩？", ["a"])["excluded_expansion_ids"] == ["a"]
    assert not resolve("这局如何获胜？")
    assert not resolve("蓝月怎么玩？", intent="exclude", excluded_expansion_ids=["a"])

    async def scenario():
        turn = {
            "options": {"edition_id": "first", "enabled_expansion_ids": ["b"]},
            "question": "这局不加扩展，只想了解月亮如何获胜？",
            "evidence_namespace": "tmp",
        }
        token = rule_agent.run_rules.set(turn)
        try:
            for name in ("search_game_rules", "get_rule_toc"):
                assert (
                    not {
                        "intent",
                        "query_expansion_ids",
                        "excluded_expansion_ids",
                        "enabled_expansion_ids",
                    }
                    & tools[name].args.keys()
                )
            found = await tools["search_game_rules"].ainvoke({"query": "setup"})
            assert found["data"]["groups"][0]["expansion_ids"] == ("b",)
            toc = await tools["get_rule_toc"].ainvoke({})
            assert toc["data"]["groups"] == found["data"]["groups"]
            turn.clear()
            turn.update(
                options={"edition_id": "first"},
                question="What if I add Blue Moon?",
                evidence_namespace="base",
            )
            base = await tools["search_game_rules"].ainvoke(
                {"query": "setup", "intent": "inquiry", "query_expansion_ids": ["a"]}
            )
            assert not base["data"]["groups"][0]["expansion_ids"]
        finally:
            rule_agent.run_rules.reset(token)

    asyncio.run(scenario())
