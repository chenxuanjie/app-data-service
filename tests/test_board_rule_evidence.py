import json
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from app_data_service.modules.board_game_agent.rule_evidence import GAME_ID, PATH, install


@pytest.fixture
def index():
    return {
        "protocol": 1,
        "game_id": GAME_ID,
        "release_id": "1" * 64,
        "revisions": [
            {"id": "rev-a", "label": "2025 English", "aliases": ["2025 英文版", "2025"]},
            {"id": "rev-b", "label": "2019 繁體", "aliases": ["2019 繁體"]},
        ],
        "chunks": [
            {
                "id": f"synthetic-{revision}",
                "content": f"Synthetic combination rule {revision}.",
                "edition_ids": [f"edition-{revision}"],
                "ruleset_ids": [f"rev-{revision}"],
                "search_terms": ["五张不同牌组合", "拆除牌"],
                "sources": [
                    {
                        "source_id": f"original-{revision}",
                        "title": f"Synthetic source {revision}",
                        "url": f"https://example.test/{revision}.pdf",
                        "language": "en" if revision == "a" else "zh-Hant",
                        "file_sha256": "2" * 64,
                        "page": 2,
                    }
                ],
            }
            for revision in ("a", "b")
        ],
    }


def _client(root=None):
    app = FastAPI()
    router = APIRouter()
    settings = {"board_game_agent": {"public_file_roots": {"rule_evidence": root}}}
    install(router, SimpleNamespace(application_settings=settings))
    app.include_router(router)
    return TestClient(app)


def test_evidence_route_preserves_scope_and_original(tmp_path, index):
    (tmp_path / f"{GAME_ID}.json").write_text(json.dumps(index), encoding="utf-8")
    with _client(str(tmp_path)) as client:
        scoped = client.post(PATH, json={"game_id": GAME_ID, "query": "2025 英文版，拆除牌？"})
        assert scoped.status_code == 200
        assert scoped.headers["cache-control"] == "no-store"
        assert scoped.json()["release_id"] == index["release_id"]
        (match,) = scoped.json()["matches"]
        assert match["id"] == "synthetic-a"
        assert match["edition_ids"] == ["edition-a"]
        assert match["revisions"] == [{"id": "rev-a", "label": "2025 English"}]
        assert match["sources"] == index["chunks"][0]["sources"]

        mixed = client.post(PATH, json={"game_id": GAME_ID, "query": "五张不同牌能不能发动组合？"})
        assert {match["id"] for match in mixed.json()["matches"]} == {
            "synthetic-a",
            "synthetic-b",
        }
        fixed = client.post(
            PATH, json={"game_id": GAME_ID, "query": "拆除牌", "ruleset_ids": ["rev-b"]}
        )
        assert fixed.json()["matches"][0]["sources"][0]["language"] == "zh-Hant"
        empty = client.post(PATH, json={"game_id": GAME_ID, "query": "午饭"})
        assert empty.json()["matches"] == []
        unknown = client.post(
            PATH, json={"game_id": GAME_ID, "query": "拆除牌", "ruleset_ids": ["rev-c"]}
        )
        assert unknown.status_code == 422
        for query in (
            "2022 英文版，拆除牌？",
            "2022 年的英文版，拆除牌？",
            "2025 年繁體版，拆除牌？",
            "2025 英文版和 2022 英文版的拆除牌？",
            "LONS-202201-10 拆除牌？",
        ):
            response = client.post(PATH, json={"game_id": GAME_ID, "query": query})
            assert response.status_code == 422
            assert response.json() == {"detail": "ruleset_unavailable"}


def test_keyword_ranking_prefers_phrases_and_rejects_numbers_alone(tmp_path, index):
    index["chunks"][0]["content"] = "Five-player setup returns one leftover Defuse."
    index["chunks"][0]["search_terms"] = ["5人局", "额外拆除牌", "拆除牌"]
    index["chunks"][1]["content"] = "There are 5 unrelated cards."
    index["chunks"][1]["search_terms"] = []
    (tmp_path / f"{GAME_ID}.json").write_text(json.dumps(index), encoding="utf-8")
    with _client(str(tmp_path)) as client:
        for count in ("5 人", "５人", "五人"):
            response = client.post(
                PATH,
                json={"game_id": GAME_ID, "query": f"2025年英文版，{count}局有几张额外拆除牌？"},
            )
            assert response.status_code == 200
            assert [match["id"] for match in response.json()["matches"]] == ["synthetic-a"]
        numeric = client.post(PATH, json={"game_id": GAME_ID, "query": "5"})
        assert numeric.json()["matches"] == []


def test_evidence_route_disallows_other_games_and_reports_missing_index():
    with _client() as client:
        assert client.post(PATH, json={"game_id": "cabo", "query": "规则"}).status_code == 404
        unavailable = client.post(PATH, json={"game_id": GAME_ID, "query": "规则"})
        assert unavailable.status_code == 503
        assert unavailable.json() == {"detail": "rule_evidence_unavailable"}
        assert client.post(PATH, json={"game_id": GAME_ID, "query": " "}).status_code == 422


def test_unresolved_index_is_unavailable(tmp_path, index):
    index["chunks"][0]["ruleset_ids"] = ["missing"]
    (tmp_path / f"{GAME_ID}.json").write_text(json.dumps(index), encoding="utf-8")
    with _client(str(tmp_path)) as client:
        assert client.post(PATH, json={"game_id": GAME_ID, "query": "规则"}).status_code == 503
