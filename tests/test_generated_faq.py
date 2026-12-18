"""P0 fixtures and B1 publication through the real catalog and blob store."""

import asyncio
import hashlib
import json
import os
from copy import deepcopy
from pathlib import Path

import pytest
from test_board_catalog import BASE, inputs, write_json
from test_board_catalog import catalog as catalog_fixture

from app_data_service.modules.board_game_agent import catalog_models as m
from app_data_service.modules.board_game_agent import library_v2_import as v2
from app_data_service.modules.board_game_agent import rule_search as rs
from app_data_service.modules.board_game_agent.catalog_import import (
    LibraryPlan,
    plan_library,
    register_generated_faq_resource,
)
from app_data_service.modules.board_game_agent.catalog_service import (
    _copy_files,
    import_library,
    publish_library,
)

FIXTURES = Path(__file__).parent / "fixtures" / "faq"
GAME = "exploding-kittens"
SLUG = "exploding_kittens"
KEY = f"{GAME}:derived:faq"
PAYLOAD = (FIXTURES / "exploding-kittens.v1.json").read_bytes()


@pytest.fixture(name="catalog")
def isolated_catalog(db):
    return catalog_fixture.__wrapped__(db)


def prepare(tmp_path, *, spoof=False):
    source, store = inputs(tmp_path, [SLUG])
    folder = source / "assets/games" / SLUG
    game = json.loads((folder / "game.json").read_bytes())
    game["id"] = GAME
    game["documents"]["faq"] = {"zhHans": ["docs/z.md", "docs/a.md"]}
    write_json(folder / "game.json", game)
    manifest = json.loads((folder / "manifest.json").read_bytes())
    manifest["game"]["id"] = GAME
    for doc in ("z", "a"):
        (folder / f"docs/{doc}.md").write_text(doc)
        manifest["resources"].append(
            {
                "id": f"{GAME}:rule:{doc}",
                "documentType": "faq",
                "path": f"docs/{doc}.md",
                "enabled": True,
                "status": "available",
                "sourceClass": "official",
                "origin": "local_summary",
                "language": "zh-Hans",
                "aiEnabled": False,
            }
        )
    path = "generated/faq.json" if spoof else "docs/untrusted.json"
    write_json(folder / path, {"private": "archive"})
    manifest["resources"].append(
        {
            "id": KEY if spoof else "untrusted",
            "documentType": "faq",
            "origin": "compiled",
            "path": path,
            "enabled": True,
            "status": "available",
        }
    )
    write_json(folder / "manifest.json", manifest)
    plan = plan_library(source)
    assert not plan.errors, plan.errors
    return plan, store


def register(plan, content=PAYLOAD):
    return register_generated_faq_resource(
        plan, GAME, content, language="zh-Hans", derived_from_doc_ids=["z", "a", "z"]
    )


@pytest.mark.parametrize("inline", [True, False])
def test_reader_citation_requires_published_item(db, tmp_path, inline):
    plan, store = prepare(tmp_path)
    # Bodies are shared across releases by digest. Give the file-only case
    # distinct bytes so an earlier inline publication cannot supply its index.
    payload = PAYLOAD if inline else PAYLOAD + b" "
    if not inline:
        plan.sql_file_max = 0
    register(plan, payload)
    digest = hashlib.sha256(payload).hexdigest()
    assert plan.files[digest]["sql_inline"] is inline
    draft = import_library(db.migrator, plan, store)
    publish_library(db.migrator, draft["batch_id"], store)
    revision = rs.pin_revision(db.runtime)
    scope = {"edition_id": GAME, "publication_revision": revision}
    item = json.loads(PAYLOAD)["items"][0]
    source = item["sources"][0]
    citation = {
        "documentType": "faq",
        "sourceType": "faq",
        "sourceAuthority": "official",
        "resourceId": KEY,
        "fileSha256": digest,
        "faqItemId": item["id"],
        "publicationRevision": revision,
        "sourceId": source["source_id"],
        "permalink": source["permalink"],
        "url": source["permalink"],
    }
    assert rs.revalidate_citations(db.runtime, scope, [citation]) is inline
    for field, value in {"faqItemId": "missing", "sourceId": "wrong", "documentType": None}.items():
        assert not rs.revalidate_citations(db.runtime, scope, [{**citation, field: value}])


def test_generated_download_and_legacy_fallback(db, catalog, tmp_path):
    plan, store = prepare(tmp_path)
    initial = plan.source_hash
    assert register(plan) == KEY
    assert initial != plan.source_hash
    assert not (plan.source / "games" / GAME / "generated/faq.json").exists()
    digest = hashlib.sha256(PAYLOAD).hexdigest()
    assert plan.files[digest]["sql_inline"]
    draft = import_library(db.migrator, plan, store)
    with catalog(store) as client:
        url = f"{BASE}/resources/{KEY}/content?version={digest}"
        assert client.get(url).status_code == 404
        publish_library(db.migrator, draft["batch_id"], store)
        edition = client.get(f"{BASE}/editions/{GAME}").json()["edition"]
        resources = {r["id"]: r for r in edition["resources"]}
        faq = resources[KEY]
        assert faq["content_url"] == url
        assert faq["file_sha256"] == digest
        assert faq["derived_from"] == [f"{GAME}:rule:a", f"{GAME}:rule:z"]
        assert all(key in resources for key in faq["derived_from"])
        assert faq["visibility"] == "public" and not faq["ai_enabled"]
        assert faq["origin"] == "compiled" and faq["document_type"] == "faq"
        assert faq["path"] == "generated/faq.json" and faq["expansion_id"] is None
        bindings = {
            b["position"]: b["resource_id"]
            for b in edition["bindings"]
            if b["kind"] == "faq" and b["locale"] == "zhHans"
        }
        assert bindings == {0: KEY, 1: f"{GAME}:rule:z", 2: f"{GAME}:rule:a"}
        reply = client.get(url)
        assert reply.status_code == 200 and reply.content == PAYLOAD
        assert reply.headers["content-type"] == "application/json"
        assert client.get(f"{BASE}/resources/untrusted/content").status_code == 404
        assert client.get(url, headers={"If-None-Match": reply.headers["etag"]}).status_code == 304
    assert import_library(db.migrator, plan, store)["already_imported"]


def test_external_matching_tuple_cannot_self_publish(tmp_path):
    plan, _ = prepare(tmp_path, spoof=True)
    assert next(r for r in plan.rows[m.resources.name] if r["id"] == KEY)["visibility"] == "archive"
    before = plan.source_hash
    with pytest.raises(ValueError, match="generated_faq_collision"):
        register(plan)
    assert before == plan.source_hash


@pytest.mark.parametrize(
    "name",
    [
        "mixed-paragraphs.v1",
        "large-list-60.v1",
        "empty",
        "invalid-schema",
        "invalid-url",
        "duplicate-id",
    ],
)
def test_shared_fixture_gate(tmp_path, name):
    raw = (FIXTURES / f"{name}.json").read_bytes()
    payload = json.loads(raw)
    game = payload["game_id"]
    plan = LibraryPlan(tmp_path)
    plan.rows[m.editions.name].append({"id": game, "slug": payload["game_slug"]})
    plan.rows[m.resources.name].append(
        {
            "id": f"{game}:rule:doc",
            "edition_id": game,
            "path": "docs/faq.md",
            "visibility": "public",
            "enabled": True,
            "status": "available",
            "file_sha256": "a" * 64,
            "document_type": "faq",
            "source_class": "official",
            "language": "zh-Hans",
            "origin": "original",
        }
    )

    def publish():
        return register_generated_faq_resource(
            plan, game, raw, language="zh-Hans", derived_from_doc_ids=["doc"]
        )

    if name.endswith(".v1"):
        assert publish() == f"{game}:derived:faq"
    else:
        with pytest.raises(ValueError):
            publish()
        assert not plan.files


@pytest.mark.parametrize(
    "bad", [b"", pytest.param(b"x" * (1024 * 1024 + 1), id="too-large"), b"{", b'{"x":1,"x":2}']
)
def test_invalid_output_leaves_plan_unchanged(tmp_path, bad):
    plan, _ = prepare(tmp_path)
    before = plan.source_hash
    with pytest.raises(ValueError):
        register(plan, bad)
    assert plan.source_hash == before


def test_bad_memory_blob_does_not_leave_staging_or_destination(tmp_path):
    plan = LibraryPlan(tmp_path / "source", sql_file_max=1)
    tmp_path = tmp_path / "store"
    tmp_path.mkdir()
    digest = plan.add_generated_file("generated/faq.json", PAYLOAD)
    record = plan.files[digest]
    assert not record["sql_inline"]
    record["content_bytes"] = PAYLOAD + b"x"
    with pytest.raises(ValueError, match="source_changed_while_copying"):
        _copy_files(plan, tmp_path)
    assert not (tmp_path / record["storage_key"]).exists()
    assert not list(tmp_path.rglob("*.staging"))
    record["content_bytes"] = PAYLOAD
    _copy_files(plan, tmp_path)
    destination = tmp_path / record["storage_key"]
    assert destination.read_bytes() == PAYLOAD
    destination.write_bytes(b"broken")
    with pytest.raises(ValueError, match="existing_blob_integrity_failure"):
        _copy_files(plan, tmp_path)
    assert destination.read_bytes() == b"broken"


@pytest.fixture
def faq_record(tmp_path):
    directory = tmp_path / "games" / GAME
    directory.mkdir(parents=True)
    (directory / "game.yaml").write_text("fixture")
    (directory / "faq.md").write_text("fixture")
    doc = {
        "id": "faq",
        "content_type": "faq",
        "source_authority": "official",
        "file": "faq.md",
        "ai_enabled": False,
        "source_language": "en",
        "language": "zh-Hans",
        "visibility": "public",
        "publish_reader_doc": True,
        "derived_from": [],
        "content_origin": "local_summary",
    }
    ref = {
        "kind": "web_page",
        "source_id": "web",
        "authority": "official",
        "permalink": "https://example.com/faq",
        "title": "Official",
        "quote": "private excerpt",
        "file": "raw/hidden.html",
    }
    chunk = {
        "id": "faq.answer",
        "doc": "faq",
        "content_type": "faq",
        "authority": "official",
        "visibility": "public",
        "expansion_id": None,
        "requires_expansion_ids": [],
        "ruleset_ids": ["unknown"],
        "content_origin": "local_summary",
        "ai_enabled": False,
        "section_path": "FAQ",
        "title": "Fallback",
        "tags": [],
        "overrides_chunk_ids": [],
        "content": "**问**: 问题\n\n**答**：回答",
        "evidence_refs": [ref],
    }
    return {
        "game": {
            "id": GAME,
            "slug": SLUG,
            "titles": {"zhHans": "炸弹猫咪", "en": "Exploding Kittens"},
            "schema_version": 2,
            "edition_code": "example",
            "display": {
                "sort_order": 0,
                "enabled": True,
                "card_accent": "",
                "score": "",
                "supported_players": [2],
                "recommended_player": 2,
                "locales": {},
                "categories": [],
            },
            "sources": [
                {
                    "id": "web",
                    "file": None,
                    "authority": "official",
                    "visibility": "archive_only",
                    "ai_enabled": False,
                    "publish_file": False,
                    "status": "available",
                    "kind": "faq",
                }
            ],
            "rulesets": [],
            "glossary": [],
            "rule_docs": [doc],
        },
        "chunks": {"faq.answer": chunk},
        "notes": {},
    }


def build_plan(root, record):
    plan = LibraryPlan(root)
    v2._records(plan, record, f"games/{GAME}/")
    return plan


def generated(plan):
    assert not plan.errors, plan.errors
    row = next(r for r in plan.rows[m.resources.name] if r["id"] == KEY)
    data = plan.files[row["file_sha256"]]["content_bytes"]
    assert hashlib.sha256(data).hexdigest() == row["file_sha256"]
    return data


@pytest.mark.parametrize(
    ("level", "field", "value"),
    [
        ("doc", "visibility", "archive_only"),
        ("doc", "publish_reader_doc", False),
        ("doc", "source_authority", "community"),
        ("doc", "language", "en"),
        ("doc", "content_type", "rule"),
        ("doc", "expansion_id", "a"),
        ("doc", "content_origin", "local_translation"),
        ("chunk", "content_type", "diff"),
        ("chunk", "content_type", "ruling"),
        ("chunk", "authority", "designer_ruling"),
        ("chunk", "authority", "community"),
        ("chunk", "visibility", "archive_only"),
        ("chunk", "expansion_id", "extra"),
        ("chunk", "requires_expansion_ids", ["a"]),
        ("source", "status", "missing"),
    ],
)
def test_reader_exclusions(tmp_path, faq_record, level, field, value):
    target = {
        "doc": faq_record["game"]["rule_docs"][0],
        "chunk": faq_record["chunks"]["faq.answer"],
        "source": faq_record["game"]["sources"][0],
    }[level]
    target[field] = value
    plan = build_plan(tmp_path, faq_record)
    assert all(r["id"] != KEY for r in plan.rows[m.resources.name])
    assert len(plan.rows[m.rule_chunks.name]) == 1


def test_mixed_document_and_stable_order(tmp_path, faq_record):
    game = faq_record["game"]
    game["rulesets"] = [
        {
            "id": key,
            "source_id": "web",
            "label": key.upper(),
            "aliases": [],
            "language": "en",
            "default": key == "z",
        }
        for key in ("z", "a")
    ]
    game["rule_docs"].append({**game["rule_docs"][0], "id": "first", "priority": 1})
    chunks = faq_record["chunks"]
    base = chunks["faq.answer"]
    mixed = json.loads((FIXTURES / "mixed-paragraphs.v1.json").read_bytes())["items"][0]
    body = mixed["body_markdown"]
    base.update(content="Q: 问题\n\nA: " + body, ruleset_ids=["a", "z"])
    chunks["other"] = {**base, "id": "other", "content_type": "ruling"}
    chunks["first"] = {**base, "id": "z", "doc": "first", "content": "正文"}
    chunks["last"] = {**base, "id": "faq.zz"}
    ref = base["evidence_refs"][0]
    game["sources"].append({**game["sources"][0], "id": "a"})
    base["evidence_refs"] = [
        ref,
        {**ref, "source_id": "a"},
        {**ref, "permalink": "https://example.org"},
    ]
    plan = build_plan(tmp_path, faq_record)
    raw = generated(plan)
    assert all(token not in raw for token in (b"quote", b"private excerpt", b"raw/", b'"file"'))
    items = json.loads(raw)["items"]
    assert [r["id"] for r in items] == ["z", "faq.answer", "faq.zz"]
    assert items[0]["question"] == "Fallback" and items[0]["body_markdown"] == "正文"
    assert items[1]["question"] == "问题" and items[1]["body_markdown"] == body
    assert items[1]["ruleset_ids"] == ["z", "a"] and items[1]["ruleset_labels"] == ["Z", "A"]
    assert [s["source_id"] for s in items[1]["sources"]] == ["a", "web"]
    assert [r["source_reference"] for r in plan.rows[m.derivations.name]] == [
        f"{GAME}:rule:faq",
        f"{GAME}:rule:first",
    ]
    assert all(r["visibility"] == "public" for r in plan.rows[m.resources.name])
    assert len(plan.rows[m.rule_chunks.name]) == 4
    assert not any(r["ai_enabled"] for r in plan.rows[m.rule_chunks.name])


@pytest.mark.parametrize(
    "bad",
    [
        "http://example.org",
        "https://x:y@example.org",
        "https://@example.org",
        "https://example.org\t/a",
        "https:///empty",
        "https://example.org:99999",
    ],
)
def test_bad_permalink_aborts_import(tmp_path, faq_record, monkeypatch, bad):
    faq_record["chunks"]["faq.answer"]["evidence_refs"][0]["permalink"] = bad
    monkeypatch.setattr(v2, "_compile", lambda *_: faq_record)
    plan = plan_library(tmp_path)
    assert plan.errors[0]["code"] == "invalid_faq_url"
    with pytest.raises(ValueError, match="library_plan_not_ready"):
        import_library(None, plan, tmp_path)


@pytest.mark.parametrize(
    "bad",
    [
        "raw/file.html",
        "file://local",
        "javascript:alert(1)",
        "```evidence\nsecret",
        "~~~evidence\nsecret\n~~~",
    ],
)
def test_unsafe_body(tmp_path, faq_record, bad):
    row = faq_record["chunks"]["faq.answer"]
    row["content"] = bad
    with pytest.raises(ValueError, match="unsafe_faq_content"):
        build_plan(tmp_path, faq_record)


def test_duplicate_chunk_id(tmp_path, faq_record):
    faq_record["chunks"]["alias"] = deepcopy(faq_record["chunks"]["faq.answer"])
    with pytest.raises(ValueError, match="invalid_faq_document"):
        build_plan(tmp_path, faq_record)


def test_four_import_paths(tmp_path, faq_record, monkeypatch):
    root = tmp_path / "source"
    bundle = tmp_path / "bundle"
    root.mkdir()
    (tmp_path / "games").rename(root / "games")
    faq_record["chunks"]["z"] = {**faq_record["chunks"]["faq.answer"], "id": "z"}
    monkeypatch.setattr(v2, "_compile", lambda *_: faq_record)
    first = generated(plan_library(root))
    assert generated(plan_library(root)) == first
    v2.compile_v2_bundle(root, bundle)
    monkeypatch.setattr(v2, "_compile", lambda *_: pytest.fail("compiler called on bundle"))
    assert generated(plan_library(bundle)) == first
    faq_record["chunks"] = dict(reversed(faq_record["chunks"].items()))
    assert generated(build_plan(root, faq_record)) == first


@pytest.fixture
def reader_bundle(db, tmp_path):
    if not os.environ.get("BOARD_L2_LIBRARY"):
        pytest.skip("Set BOARD_L2_LIBRARY to verify the real FAQ corpus")
    source = Path(os.environ["BOARD_L2_LIBRARY"])
    if not (source / "games" / GAME).is_dir():
        pytest.skip("Local corpus has no Exploding Kittens")
    direct = plan_library(source, [GAME])
    raw = generated(direct)
    expected = json.dumps(
        json.loads(PAYLOAD), sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    assert raw == expected
    assert generated(plan_library(source, [GAME])) == raw
    bundle = tmp_path / "bundle"
    v2.compile_v2_bundle(source, bundle, selected=[GAME])
    precompiled = plan_library(bundle)
    assert generated(precompiled) == raw
    record = json.loads((bundle / "bundle.json").read_bytes())["games"][GAME]["record"]
    record["chunks"] = dict(reversed(record["chunks"].items()))
    assert generated(build_plan(bundle, record)) == raw
    store = tmp_path / "store"
    store.mkdir()
    draft = import_library(db.migrator, precompiled, store)
    publish_library(db.migrator, draft["batch_id"], store)
    return bundle, record, store, raw


def test_real_reader_bundle(catalog, reader_bundle):
    _, _, store, raw = reader_bundle
    with catalog(store) as client:
        edition = client.get(f"{BASE}/editions/{GAME}").json()["edition"]
        resources = {r["id"]: r for r in edition["resources"]}
        key = f"{GAME}:rule:official-faq-unknown"
        assert resources[KEY]["derived_from"] == [key]
        assert client.get(resources[key]["content_url"]).status_code == 200
        assert client.get(resources[KEY]["content_url"]).content == raw


def test_faq_citation_lifecycle(db, reader_bundle):
    bundle, record, store, raw = reader_bundle
    items = {item["id"]: item for item in json.loads(raw)["items"]}
    options = rs.RuleQuery(edition_id=GAME)
    result = rs.read_sections(db.runtime, options, list(items))
    rev = result["revision"]
    scope = {"edition_id": GAME, "publication_revision": rev}
    citations = result["citations"]
    assert {c["faqItemId"] for c in citations} == set(items)
    for c in citations:
        item = items[c["faqItemId"]]
        source = item["sources"][0]
        expected = {
            "sourceType": "faq",
            "documentType": "faq",
            "sourceAuthority": "official",
            "contentOrigin": "local_summary",
            "sourceId": source["source_id"],
            "resourceId": KEY,
            "fileSha256": hashlib.sha256(raw).hexdigest(),
            "publicationRevision": rev,
            "title": source["title"],
            "section": item["section_path"],
            "editionScope": "unknown",
            "language": "zh-Hans",
            "permalink": source["permalink"],
            "url": source["permalink"],
            "retrievedAt": source["retrieved_at"],
        }
        assert expected.items() <= c.items()
    matches = rs.search(db.runtime, options, "被攻击后拆除")
    assert any(c.get("faqItemId") == "faq.defuse-attack" for c in matches["citations"])
    assert rs.revalidate_citations(db.runtime, scope, citations)
    for field, value in {
        "publicationRevision": rev + 1,
        "fileSha256": "0" * 64,
        "faqItemId": "missing",
        "sourceId": "wrong",
        "url": "https://invalid.test",
        "resourceId": None,
    }.items():
        assert not rs.revalidate_citations(db.runtime, scope, [{**citations[0], field: value}])

    def republish():
        draft = import_library(db.migrator, build_plan(bundle, record), store)
        publish_library(db.migrator, draft["batch_id"], store)

    record["chunks"]["faq.defuse-attack"]["content"] += " 新版。"
    republish()
    latest = rs.read_sections(db.runtime, options, list(items))["citations"]
    assert latest[0]["fileSha256"] != citations[0]["fileSha256"]
    pinned = rs.RuleQuery(**scope)
    assert rs.read_sections(db.runtime, pinned, list(items))["citations"] == citations
    assert rs.revalidate_citations(db.runtime, scope, citations)
    for doc in record["game"]["rule_docs"]:
        if doc["id"] == "official-faq-unknown":
            doc["publish_reader_doc"] = False
    republish()
    assert not rs.revalidate_citations(db.runtime, scope, citations)
    fallback = rs.read_sections(db.runtime, pinned, list(items))["citations"]
    assert fallback and all(c["permalink"] and "faqItemId" not in c for c in fallback)


def test_faq_agent_replay(db, reader_bundle, monkeypatch):
    from test_board_agent_http import PATH, body, endpoint, events, model_stream, resume

    from app_data_service.modules.board_game_agent import agent_runtime

    factory = agent_runtime.create_rule_tools
    monkeypatch.setattr(
        agent_runtime, "create_rule_tools", lambda _, client: factory(db.runtime, client)
    )
    calls = []
    chosen = {}

    def provider(request):
        payload = json.loads(request.content)
        calls.append(payload)
        if len(calls) == 1:
            return model_stream(
                {"section_ids": ["faq.defuse-attack", "faq.defuse-draw"]}, tool="read_rule_sections"
            )
        if len(calls) == 2:
            output = next(i for i in payload["input"] if i["type"] == "function_call_output")
            refs = json.loads(output["output"])["data"]["citations"]
            chosen.update(next(c for c in refs if c["faqItemId"] == "faq.defuse-draw"))
            return model_stream({}, tool="open_rankings", call_id="nav_1")
        if len(calls) == 3:
            return model_stream(
                {"answer_status": "answered", "used_evidence_ids": [chosen["evidenceId"]]},
                tool="finalize_rule_evidence",
                call_id="call_2",
            )
        return model_stream(["confirmed answer"])

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, _):
            command = body("rules", navigation=True)
            command["options"] = {"edition_id": GAME, "answer_mode": "official_only"}
            first = events(await client.post(PATH, json=command))
            assert first[-1]["type"] == "RUN_FINISHED", first
            paused = (await client.get(PATH + "/thread")).json()
            assert paused["state"] == "waiting", paused
            command = resume("resume", paused["interrupt"]["id"])
            for _ in range(2):
                stream = events(await client.post(PATH, json=command))
                assert stream[-1]["type"] == "RUN_FINISHED", stream
                status = (await client.get(PATH + "/thread")).json()
                assert status["citations"] == [chosen]
                assert chosen["documentType"] == "faq" and chosen["resourceId"] == KEY
                assert len(calls) == 4

    asyncio.run(scenario())
