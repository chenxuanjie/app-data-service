"""P0 fixtures and B1 publication through the real catalog and blob store."""

import asyncio
import hashlib
import importlib.util
import json
import os
import shutil
import sys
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
PAYLOAD = (FIXTURES / "exploding-kittens.v2.json").read_bytes()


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
    assert not rs.revalidate_citations(db.runtime, scope, [citation])  # no eligible chunk
    for field, value in {"faqItemId": "missing", "sourceId": "wrong", "documentType": None}.items():
        assert not rs.revalidate_citations(db.runtime, scope, [{**citation, field: value}])


def test_generated_download_without_legacy_fallback(db, catalog, tmp_path):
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
        assert faq["derived_from"] == []
        assert f"{GAME}:rule:z" not in resources
        assert faq["visibility"] == "public" and not faq["ai_enabled"]
        assert faq["origin"] == "compiled" and faq["document_type"] == "faq"
        assert faq["path"] == "generated/faq.json" and faq["expansion_id"] is None
        bindings = {
            b["position"]: b["resource_id"]
            for b in edition["bindings"]
            if b["kind"] == "faq" and b["locale"] == "zhHans"
        }
        assert bindings == {0: KEY}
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

    with pytest.raises(ValueError):
        publish()
    assert not plan.files


@pytest.mark.parametrize(
    "path,value,outcome", json.loads((FIXTURES / "cases.v2.json").read_bytes())
)
def test_contract(path, value, outcome):
    from app_data_service.modules.board_game_agent.generated_faq import validate_faq

    sample = json.loads((FIXTURES / "fixture.v2.json").read_bytes())
    target = sample
    *keys, last = path.split("/")
    for key in keys:
        target = target[int(key) if key.isdigit() else key]
    target[last] = value
    if outcome == "ok":
        validate_faq(sample, GAME, SLUG)
    else:
        with pytest.raises(ValueError):
            validate_faq(sample, GAME, SLUG)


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
        "derived_from": ["web"],
        "ruleset_ids": ["unknown"],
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
        "content": "**问**：问题\n\n**答**：回答",
        "evidence_refs": [ref],
        "reader": True,
        "content_processing": "ai_summary",
        "disputed": False,
    }
    payload = json.loads(PAYLOAD)
    payload["items"][0].update(
        id="faq.answer",
        question="问题",
        body_markdown="回答",
        content_origin="local_summary",
        content_processing="ai_summary",
        sources=[
            dict(
                source_id="web",
                authority="official",
                author_role="support",
                permalink=ref["permalink"],
                title="Official",
                retrieved_at="2026-01-01",
            )
        ],
    )
    return {
        "reader_faq": payload,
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
                    "retrieved_at": "2026-01-01",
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
        ("chunk", "content_type", "strategy"),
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
    with pytest.raises(ValueError):
        build_plan(tmp_path, faq_record)


def test_mixed_document_and_stable_order(tmp_path, faq_record):
    doc = faq_record["game"]["rule_docs"][0]
    doc.update(ai_enabled=True, content_origin="local_translation")
    chunks = faq_record["chunks"]
    base = chunks["faq.answer"]
    base.update(ai_enabled=True, content_origin="local_translation")
    chunks["second"] = {**base, "id": "second", "content_processing": "faithful"}
    payload = faq_record["reader_faq"]
    first = payload["items"][0]
    first["content_origin"] = "local_translation"
    payload["items"].append({**first, "id": "second", "order": 2, "content_processing": "faithful"})
    payload["item_count"] = 2
    plan = build_plan(tmp_path, faq_record)
    assert [row["ai_enabled"] for row in plan.rows[m.rule_chunks.name]] == [False, True]
    original = generated(plan)
    assert b"private excerpt" not in original and b"raw/" not in original
    faq_record["chunks"] = dict(reversed(chunks.items()))
    assert generated(build_plan(tmp_path, faq_record)) == original
    doc["ai_enabled"] = False
    assert not any(
        row["ai_enabled"] for row in build_plan(tmp_path, faq_record).rows[m.rule_chunks.name]
    )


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
    assert plan.errors[0]["code"] == "evidence"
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
    with pytest.raises(ValueError, match="projection"):
        build_plan(tmp_path, faq_record)


def test_duplicate_chunk_id(tmp_path, faq_record):
    faq_record["chunks"]["alias"] = deepcopy(faq_record["chunks"]["faq.answer"])
    with pytest.raises(ValueError, match="reader"):
        build_plan(tmp_path, faq_record)


def test_four_import_paths(tmp_path, faq_record, monkeypatch):
    root = tmp_path / "source"
    bundle = tmp_path / "bundle"
    root.mkdir()
    (tmp_path / "games").rename(root / "games")
    faq_record["chunks"]["z"] = {**faq_record["chunks"]["faq.answer"], "id": "z", "reader": False}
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
    # The real library can add entries independently of the frozen unit fixture.
    data = json.loads(raw)
    baseline = json.loads(PAYLOAD)
    assert data["game_id"] == baseline["game_id"]
    assert data["schema_version"] == baseline["schema_version"]
    items = {item["id"]: item for item in data["items"]}
    assert data["item_count"] == len(data["items"]) == len(items)
    for sample in baseline["items"]:
        assert items[sample["id"]] == sample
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
        assert resources[KEY]["derived_from"] == []
        assert key not in resources
        assert client.get(resources[KEY]["content_url"]).content == raw


def test_faq_citation_lifecycle(db, reader_bundle):
    bundle, record, store, raw = reader_bundle
    items = {
        item["id"]: item
        for item in json.loads(raw)["items"]
        if item["authority"] == "official" and record["chunks"][item["id"]]["ai_enabled"]
    }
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
            "contentOrigin": "local_translation",
            "sourceId": source["source_id"],
            "resourceId": KEY,
            "fileSha256": hashlib.sha256(raw).hexdigest(),
            "publicationRevision": rev,
            "title": source["title"],
            "section": record["chunks"][item["id"]]["section_path"],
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
    target = next(i for i in record["reader_faq"]["items"] if i["id"] == "faq.defuse-attack")
    target["body_markdown"] += " 新版。"
    republish()
    latest = rs.read_sections(db.runtime, options, list(items))["citations"]
    assert latest[0]["fileSha256"] != citations[0]["fileSha256"]
    pinned = rs.RuleQuery(**scope)
    assert rs.read_sections(db.runtime, pinned, list(items))["citations"] == citations
    assert rs.revalidate_citations(db.runtime, scope, citations)
    reader_docs = set()
    for item in record["reader_faq"]["items"]:
        chunk = record["chunks"][item["id"]]
        reader_docs.add(chunk["doc"])
        chunk["reader"] = False
    for doc in record["game"]["rule_docs"]:
        if doc["id"] in reader_docs:
            doc["publish_reader_doc"] = False
    for image in record["game"]["media"]:
        if image["role"] == "faq_inline" and not image.get("expansion_id"):
            image["publish_file"] = False
    record["reader_faq"] = None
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
            chosen.update(next(c for c in refs if c.get("faqItemId") == "faq.defuse-attack"))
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


def test_illustrated_reader_and_ruling_permissions(db, catalog, reader_bundle):
    bundle, record, store, _ = reader_bundle
    game = record["game"]
    picture = next(x for x in game["media"] if x["id"] == "defuse-draw-01")
    assert picture["publish_file"]
    payload = record["reader_faq"]
    key = "faq.community-57639"
    row = record["chunks"][key]
    doc = next(d for d in game["rule_docs"] if d["id"] == row["doc"])
    community = next(x for x in payload["items"] if x["id"] == key)
    assert not row["ai_enabled"]

    def publish():
        plan = build_plan(bundle, record)
        assert not any(b["kind"] == "faq_inline" for b in plan.rows[m.bindings.name])
        draft = import_library(db.migrator, plan, store)
        publish_library(db.migrator, draft["batch_id"], store)
        return rs.pin_revision(db.runtime)

    revision = publish()
    opt = rs.RuleQuery(edition_id=GAME, answer_mode="library_all")
    assert not rs.read_sections(db.runtime, opt, [key])["citations"]
    url = (
        f"{BASE}/resources/{GAME}:media:defuse-draw-01/content?"
        f"publication_revision={revision}&version="
    )
    with catalog(store) as client:
        image = client.get(url + picture["sha256"])
        assert image.status_code == 200
        assert hashlib.sha256(image.content).hexdigest() == picture["sha256"]
        assert (
            client.get(
                url + picture["sha256"], headers={"If-None-Match": image.headers["etag"]}
            ).status_code
            == 304
        )
        assert client.get(url + "a" * 64).status_code == 404
        assert (
            client.get(f"{BASE}/resources/{GAME}:source:defuse-draw-01/content").status_code == 404
        )
        picture["publish_file"] = False
        with pytest.raises(ValueError):
            publish()
        assert rs.pin_revision(db.runtime) == revision
        assert client.get(url + picture["sha256"]).status_code == 200
        record["chunks"]["faq.defuse-draw"]["reader"] = False
        payload["items"] = [x for x in payload["items"] if x["id"] != "faq.defuse-draw"]
        payload["item_count"] = len(payload["items"])
        for order, item in enumerate(payload["items"], 1):
            item["order"] = order
            sibling = record["chunks"][item["id"]]
            if sibling["doc"] == row["doc"]:
                # Origin belongs to the document. Only the target gets AI permission.
                sibling["content_origin"] = item["content_origin"] = "local_translation"
        community.update(content_processing="faithful", content_origin="local_translation")
        row.update(
            ai_enabled=True, content_origin="local_translation", content_processing="faithful"
        )
        doc.update(ai_enabled=True, content_origin="local_translation")
        rev = publish()
        assert client.get(url + picture["sha256"]).status_code == 404
    assert not rs.read_sections(db.runtime, rs.RuleQuery(edition_id=GAME), [key])["citations"]
    for mode in ("library_all", "smart_supplement"):
        result = rs.read_sections(
            db.runtime, rs.RuleQuery(edition_id=GAME, answer_mode=mode), [key]
        )
        assert not result["web_matches"]
        (citation,) = result["citations"]
        assert citation["faqItemId"] == key and citation["sourceAuthority"] == "community"
        scope = dict(edition_id=GAME, publication_revision=rev, answer_mode=mode)
        assert rs.revalidate_citations(db.runtime, scope, [citation])
        assert not rs.revalidate_citations(
            db.runtime, {**scope, "answer_mode": "official_only"}, [citation]
        )
        assert not rs.revalidate_citations(
            db.runtime, scope, [{**citation, "sourceAuthority": "official"}]
        )
    doc["ai_enabled"] = False
    publish()
    assert not rs.revalidate_citations(db.runtime, scope, [citation])
    assert not rs.read_sections(db.runtime, opt, [key])["citations"]


def test_exported_reader_schema():
    from app_data_service.modules.board_game_agent.generated_faq import Document

    assert Document.model_json_schema() == json.loads((FIXTURES / "faq.schema.json").read_bytes())


def test_disputed_or_edited_cannot_override_ai(tmp_path, faq_record):
    doc = faq_record["game"]["rule_docs"][0]
    doc.update(ai_enabled=True, content_origin="local_translation")
    row = faq_record["chunks"]["faq.answer"]
    row.update(reader=False, ai_enabled=True, content_origin="local_translation")
    faq_record["reader_faq"] = None
    for process, disputed in [
        ("ai_summary", False),
        ("ai_synthesis", False),
        ("ai_edited", False),
        ("faithful", True),
    ]:
        row.update(content_processing=process, disputed=disputed)
        assert not build_plan(tmp_path, faq_record).rows[m.rule_chunks.name][0]["ai_enabled"]


def test_expansion_faq_is_scoped(tmp_path, faq_record):
    r = faq_record
    game = r["game"]
    game["expansions"] = [
        dict(
            id="pantheon",
            titles={"zhHans": "万神殿"},
            kind="major_expansion",
            compatible_rulesets="all",
            aliases=[],
            requires=[],
            status="complete",
            display={"score": "8.4"},
        )
    ]
    r["expansion_relations"] = {"pantheon": {"incompatible": {}}}
    faq = r.pop("reader_faq")
    r["expansion_faq"] = {"pantheon": faq}
    faq.update(expansion_id="pantheon", expansion_title="万神殿")
    game["rule_docs"][0]["expansion_id"] = "pantheon"
    for obj in (faq["items"][0], r["chunks"]["faq.answer"]):
        obj.update(expansion_id="pantheon", requires_expansion_ids=["pantheon"])
    plan = build_plan(tmp_path, r)
    assert plan.rows[m.expansions.name][0]["display"]["score"] == "8.4"
    (generated_row,) = [x for x in plan.rows[m.resources.name] if x["origin"] == "compiled"]
    assert generated_row["path"] == "generated/expansions/pantheon/faq.json"
    assert generated_row["expansion_id"] == "pantheon"
    assert not plan.rows[m.bindings.name]
    faq["items"][0]["requires_expansion_ids"] = []
    with pytest.raises(ValueError):
        build_plan(tmp_path, r)


def test_ruling_publish_reader_doc_without_faq_v2_is_rejected(tmp_path, faq_record):
    doc = faq_record["game"]["rule_docs"][0]
    doc.update(content_type="ruling", publish_reader_doc=True)
    chunk = faq_record["chunks"]["faq.answer"]
    chunk.update(content_type="ruling", reader=False)
    faq_record["reader_faq"] = None
    with pytest.raises(ValueError, match="ruling_reader_doc_requires_faq_v2"):
        build_plan(tmp_path, faq_record)


def test_real_skill_compiler_cross_repo_contract(tmp_path, monkeypatch):
    compiler_path = Path(
        os.environ.get(
            "BOARD_LIBRARY_COMPILER",
            r"C:\Study\MyCode\MyProject\aiConfig\skills\board-game-agent\scripts\bga_lib.py",
        )
    )
    if not compiler_path.is_file():
        pytest.skip("Skill bga_lib.py not found for cross-repo contract test")
    compiler_python = os.environ.get("BOARD_LIBRARY_COMPILER_PYTHON")
    if not compiler_python:
        if importlib.util.find_spec("PIL"):
            compiler_python = sys.executable
        else:
            compiler_python = shutil.which("python") or shutil.which("python3")
    if not compiler_python:
        pytest.skip("Python interpreter with Pillow not found for Skill compiler test")
    game_dir = tmp_path / "games" / "cross-demo"
    (game_dir / "raw").mkdir(parents=True)
    (game_dir / "rules").mkdir(parents=True)
    pdf = (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>\nendobj\n"
        b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n"
        b"0000000058 00000 n \n0000000115 00000 n \n"
        b"trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n190\n%%EOF\n"
    )
    (game_dir / "raw" / "manual.pdf").write_bytes(pdf)
    post = b'{"answer": "Yes"}'
    (game_dir / "raw" / "se-100.json").write_bytes(post)
    (game_dir / "rules" / "base.md").write_text(
        "# 核心阶段 <!-- p.1-1 -->\n\n## 开局 (Start) <!-- id: setup.start -->\n开局正文。\n",
        encoding="utf-8",
    )
    (game_dir / "rules" / "community-faq.md").write_text(
        "# 社区问答\n\n"
        "## 能否跳过 <!-- id: faq.skip | reader: true"
        " | processing: faithful | disputed: false -->\n\n"
        "**问**：可以跳过吗？\n\n"
        "**答**：可以。\n\n"
        "```evidence\n"
        "- {kind: web_post, source_id: se-100, "
        'permalink: "https://boardgames.stackexchange.com/a/101", '
        'post_id: "101", '
        'question_url: "https://boardgames.stackexchange.com/questions/100", '
        'author: "Alice", author_role: "community", posted_at: "2024-01-01", '
        'authority: community, quote: "Yes"}\n'
        "```\n",
        encoding="utf-8",
    )
    (game_dir / "rules" / "eval.yaml").write_text(
        "schema_version: 2\ngame_id: cross-demo\ncases:\n"
        + "".join(
            f"- {{id: q{i}, query: '问题{i}', blind: {'true' if i < 5 else 'false'}, "
            f"required_chunks: [setup.start], expected_verdict: '是'}}\n"
            for i in range(12)
        ),
        encoding="utf-8",
    )
    (game_dir / "game.yaml").write_text(
        "schema_version: 2\n"
        "id: cross-demo\n"
        "slug: cross_demo\n"
        "edition_code: first\n"
        "bgg_id: 999999\n"
        "titles: {zhHans: 跨仓测试, en: Cross Demo}\n"
        "coverage:\n"
        "  rules_en: complete\n"
        "  rules_zh: missing\n"
        "  faq: partial\n"
        "  errata: missing\n"
        "  images: missing\n"
        "  notes: ''\n"
        "rulesets:\n"
        "  - id: first\n"
        "    label: 第一版\n"
        "    language: en\n"
        "    default: true\n"
        "    aliases: []\n"
        "    source_id: manual\n"
        "sources:\n"
        "  - id: manual\n"
        "    file: raw/manual.pdf\n"
        "    kind: rulebook\n"
        "    authority: official\n"
        "    language: en\n"
        "    status: available\n"
        "    source_url: https://example.invalid/manual.pdf\n"
        "    retrieved_at: '2026-01-01'\n"
        f"    sha256: '{hashlib.sha256(pdf).hexdigest()}'\n"
        "    acquisition_basis: test\n"
        "    visibility: public\n"
        "    publish_file: true\n"
        "    ai_enabled: true\n"
        "  - id: se-100\n"
        "    file: raw/se-100.json\n"
        "    kind: faq\n"
        "    authority: community\n"
        "    language: en\n"
        "    status: available\n"
        "    source_url: https://boardgames.stackexchange.com/questions/100\n"
        "    retrieved_at: '2026-01-01'\n"
        f"    sha256: '{hashlib.sha256(post).hexdigest()}'\n"
        "    acquisition_basis: test\n"
        "    visibility: archive_only\n"
        "    publish_file: false\n"
        "    ai_enabled: false\n"
        "rule_docs:\n"
        "  - id: base\n"
        "    file: rules/base.md\n"
        "    ruleset_ids: [first]\n"
        "    language: zh-Hans\n"
        "    source_language: en\n"
        "    source_authority: official\n"
        "    content_origin: local_translation\n"
        "    content_type: rule\n"
        "    derived_from: [manual]\n"
        "    visibility: public\n"
        "    publish_reader_doc: true\n"
        "    ai_enabled: true\n"
        "  - id: cfaq\n"
        "    file: rules/community-faq.md\n"
        "    ruleset_ids: [unknown]\n"
        "    language: zh-Hans\n"
        "    source_language: en\n"
        "    source_authority: community\n"
        "    content_origin: local_translation\n"
        "    content_type: faq\n"
        "    derived_from: [se-100]\n"
        "    visibility: public\n"
        "    publish_reader_doc: true\n"
        "    ai_enabled: true\n"
        "glossary: []\n"
        "display:\n"
        "  enabled: true\n"
        "  sort_order: 0\n"
        "  card_accent: '0xFF123456'\n"
        "  score: ''\n"
        "  supported_players: [2]\n"
        "  recommended_player: 2\n"
        "  categories: [family]\n"
        "  locales:\n"
        "    zhHans: {title: 跨仓测试}\n"
        "    en: {title: Cross Demo}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("BOARD_LIBRARY_COMPILER", str(compiler_path))
    monkeypatch.setenv("BOARD_LIBRARY_COMPILER_PYTHON", compiler_python)
    plan = plan_library(tmp_path)
    assert not plan.errors, plan.errors
    chunks = {c["chunk_id"]: c for c in plan.rows[m.rule_chunks.name]}
    assert chunks["setup.start"]["section_path"] == "核心阶段 > 开局 (Start)"
    assert chunks["faq.skip"]["ai_enabled"] is True
    assert any(r["id"] == "cross-demo:derived:faq" for r in plan.rows[m.resources.name])
