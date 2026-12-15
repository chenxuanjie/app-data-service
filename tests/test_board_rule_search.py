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
