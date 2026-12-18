"""P0 fixtures and B1 publication through the real catalog and blob store."""

import hashlib
import json
from pathlib import Path

import pytest
from test_board_catalog import BASE, inputs, write_json
from test_board_catalog import catalog as catalog_fixture

from app_data_service.modules.board_game_agent import catalog_models as m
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
