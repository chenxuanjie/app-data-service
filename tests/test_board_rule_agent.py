"""Evidence confirmation and Loomex's separate Responses search contract."""

import asyncio
import json

import httpx
import pytest

from app_data_service.ai.provider import ProviderSettings
from app_data_service.modules.board_game_agent import rule_agent


def test_confirmation_rejects_stale_scope_and_keeps_conflict_sides():
    turn = {
        "options": {"answer_mode": "library_all"},
        "required": True,
        "scope": {"publication_revision": 7},
        "groups": [{"id": "g"}],
        "conflicts": [[["Ea"], ["Eb"]]],
        "candidates": {
            "Ea": {"sourceAuthority": "official", "group": "g", "publicationRevision": 7},
            "Eb": {"sourceAuthority": "official", "group": "g", "publicationRevision": 7},
        },
    }
    assert rule_agent.finalize(turn, "conflict", ["Ea"])["code"] == "invalid_rule_evidence"
    assert turn["repair_used"]
    final = rule_agent.finalize(turn, "conflict", ["Eb", "Ea", "Eb"])
    assert final["code"] == "rule_evidence_finalized"
    assert final["data"]["usedEvidenceIds"] == ["Eb", "Ea"]
    assert rule_agent.finalize(turn, "conflict", ["Eb", "Ea"]) == final
    assert rule_agent.finalize(turn, "answered", ["Ea"])["code"] == "rule_evidence_frozen"


@pytest.mark.parametrize("stage", ["completed", "no_citation", "drop", "no_search"])
def test_web_search_requires_completion_and_actual_citations(stage):
    calls = []

    def respond(request):
        calls.append(json.loads(request.content))
        frames = [{"type": "response.output_text.delta", "delta": "Referenced ruling"}]
        if stage != "no_search":
            frames.append({"type": "response.web_search_call.completed"})
        if stage != "drop":
            annotations = (
                []
                if stage == "no_citation"
                else [
                    {"type": "url_citation", "url": "https://example.org/ruling", "title": "Ruling"}
                ]
            )
            frames.append(
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "output": [
                            {"content": [{"annotations": annotations}]},
                        ],
                    },
                }
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text="".join("data: " + json.dumps(frame) + "\n\n" for frame in frames),
        )

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            return await rule_agent.fetch_web_evidence(
                client,
                ProviderSettings("fixture", "https://provider.invalid/v1"),
                "Example",
                "How do I set up?",
            )

    result = asyncio.run(scenario())
    assert len(calls) == 1
    assert calls[0]["tools"] == [{"type": "web_search"}] and calls[0]["store"] is False
    if stage == "completed":
        assert result == ("Referenced ruling", [("https://example.org/ruling", "Ruling")])
    else:
        assert result is None


@pytest.mark.parametrize("preset,allowed", [(None, True), ("missing", False)])
def test_smart_missing_library_web_scope(monkeypatch, preset, allowed):
    def missing(*args):
        raise rule_agent.rules.RuleSearchError("rules_unavailable", 404)

    async def confirmed(*args):
        return "supported", [("https://example.org/rules", "Rules")]

    monkeypatch.setattr(rule_agent.rules, "pin_revision", lambda _: 1)
    monkeypatch.setattr(rule_agent.rules, "read_toc", missing)
    monkeypatch.setattr(rule_agent.rules, "revalidate_citations", lambda *_: True)
    monkeypatch.setattr(rule_agent, "fetch_web_evidence", confirmed)
    options = {"edition_id": "first", "answer_mode": "smart_supplement"}
    if preset:
        options["ruleset_id"] = preset
    turn = {"options": options, "question": "setup", "evidence_namespace": "a"}

    async def scenario():
        tools = {item.name: item for item in rule_agent.create_rule_tools(None)}
        token = rule_agent.run_rules.set(turn)
        try:
            result = await tools["get_rule_toc"].ainvoke({})
            assert result["code"] == "rules_unavailable"
            web = await tools["web_search_rules"].ainvoke({"game_title": "first", "query": "setup"})
            assert (web["status"] == "succeeded") is allowed
            if allowed:
                assert web["data"]["citations"][0]["sourceType"] == "web_search"
                assert "last_failure" not in turn
        finally:
            rule_agent.run_rules.reset(token)

    asyncio.run(scenario())


def test_rule_tools_bind_edition_from_turn_and_reject_unbound_context(monkeypatch):
    seen = []

    def stub_read_toc(engine, query):
        seen.append(("toc", query.edition_id, query.ruleset_id, query.ruleset_ids))
        return {
            "revision": 3,
            "groups": [{"id": "first/ruling", "ruleset_id": "first", "expansion_ids": []}],
            "sections": [],
        }

    def stub_search(engine, query, text):
        seen.append(("search", query.edition_id, query.ruleset_id, query.ruleset_ids, text))
        return {
            "revision": 3,
            "groups": [{"id": "first/ruling", "ruleset_id": "first", "expansion_ids": []}],
            "official_matches": [],
            "community_matches": [],
            "web_matches": [],
            "related_notes": [],
            "potential_conflicts": [],
            "citations": [],
        }

    def stub_sections(engine, query, section_ids):
        seen.append(("sections", query.edition_id, section_ids))
        return {
            "revision": 3,
            "groups": [{"id": "first/ruling", "ruleset_id": "first", "expansion_ids": []}],
            "official_matches": [],
            "community_matches": [],
            "web_matches": [],
            "related_notes": [],
            "potential_conflicts": [],
            "citations": [],
        }

    monkeypatch.setattr(rule_agent.rules, "pin_revision", lambda _: 3)
    monkeypatch.setattr(rule_agent.rules, "read_toc", stub_read_toc)
    monkeypatch.setattr(rule_agent.rules, "search", stub_search)
    monkeypatch.setattr(rule_agent.rules, "read_sections", stub_sections)

    tools = {item.name: item for item in rule_agent.create_rule_tools(None)}
    for name in ("get_rule_toc", "search_game_rules", "read_rule_sections"):
        assert "edition_id" not in tools[name].args_schema.model_json_schema()["properties"]

    async def scenario():
        unbound = {"options": {"answer_mode": "official_only"}, "question": "setup"}
        token = rule_agent.run_rules.set(unbound)
        try:
            denied = await tools["get_rule_toc"].ainvoke({})
            assert denied == {
                "status": "failed",
                "code": "rule_edition_out_of_scope",
                "data": {"edition_id": None},
            }
        finally:
            rule_agent.run_rules.reset(token)

        turn = {
            "options": {"edition_id": "exploding-kittens", "answer_mode": "official_only"},
            "question": "setup",
            "evidence_namespace": "a",
        }
        token = rule_agent.run_rules.set(turn)
        try:
            assert (await tools["get_rule_toc"].ainvoke({}))["status"] == "succeeded"
            assert (await tools["search_game_rules"].ainvoke({"query": "setup"}))[
                "status"
            ] == "succeeded"
            assert (await tools["read_rule_sections"].ainvoke({"section_ids": ["base"]}))[
                "status"
            ] == "succeeded"
        finally:
            rule_agent.run_rules.reset(token)

    asyncio.run(scenario())
    assert seen == [
        ("toc", "exploding-kittens", None, []),
        ("search", "exploding-kittens", None, [], "setup"),
        ("sections", "exploding-kittens", ["base"]),
    ]


def test_rule_tools_accept_pinned_printing_aliases_and_reject_switches(monkeypatch):
    aliases = {
        "en-2025": "en-2025",
        "lons-202504-79": "en-2025",
        "en-2022": "en-2022",
        "14jan22": "en-2022",
    }

    def fake_resolve(engine, edition_id, revision, requested):
        resolved = []
        for label in requested:
            key = aliases.get(label.casefold())
            if not key:
                return None
            if key not in resolved:
                resolved.append(key)
        return resolved

    def fake_toc(engine, query):
        if query.ruleset_id == "en-2017":
            raise rule_agent.rules.RuleSearchError("ruleset_unavailable", ruleset_id="en-2017")
        return {
            "revision": 4,
            "groups": [{"id": "en-2025/ruling", "ruleset_id": "en-2025", "expansion_ids": []}],
            "sections": [{"chunk_id": "ek25.explode"}],
        }

    def fake_search(engine, query, text):
        if query.ruleset_id == "en-2017":
            raise rule_agent.rules.RuleSearchError("ruleset_unavailable", ruleset_id="en-2017")
        return {
            "revision": 4,
            "groups": [{"id": "en-2025/ruling", "ruleset_id": "en-2025", "expansion_ids": []}],
            "official_matches": [],
            "community_matches": [],
            "web_matches": [],
            "related_notes": [],
            "potential_conflicts": [],
            "citations": [],
        }

    monkeypatch.setattr(rule_agent.rules, "pin_revision", lambda _: 4)
    monkeypatch.setattr(rule_agent.rules, "resolve_rulesets", fake_resolve)
    monkeypatch.setattr(rule_agent.rules, "read_toc", fake_toc)
    monkeypatch.setattr(rule_agent.rules, "search", fake_search)
    tools = {item.name: item for item in rule_agent.create_rule_tools(object())}

    async def scenario():
        turn = {
            "options": {
                "edition_id": "exploding-kittens",
                "ruleset_id": "en-2025",
                "answer_mode": "official_only",
            },
            "question": "LONS-202504-79 elimination",
            "evidence_namespace": "a",
        }
        token = rule_agent.run_rules.set(turn)
        try:
            toc = await tools["get_rule_toc"].ainvoke({"ruleset_id": "LONS-202504-79"})
            assert toc["status"] == "succeeded"

            found = await tools["search_game_rules"].ainvoke(
                {"query": "elimination", "ruleset_ids": ["LONS-202504-79"]}
            )
            assert found["status"] == "succeeded"

            canonical = await tools["search_game_rules"].ainvoke(
                {"query": "elimination", "ruleset_ids": ["en-2025"]}
            )
            assert canonical["status"] == "succeeded"

            switched = await tools["search_game_rules"].ainvoke(
                {"query": "elimination", "ruleset_ids": ["en-2022"]}
            )
            assert switched["code"] == "rule_scope_already_pinned"

            switched_alias = await tools["search_game_rules"].ainvoke(
                {"query": "elimination", "ruleset_ids": ["14JAN22"]}
            )
            assert switched_alias["code"] == "rule_scope_already_pinned"

            unknown_print = await tools["search_game_rules"].ainvoke(
                {"query": "elimination", "ruleset_ids": ["en-2017"]}
            )
            assert unknown_print["code"] == "rule_scope_already_pinned"
        finally:
            rule_agent.run_rules.reset(token)

        missing_preset = {
            "options": {
                "edition_id": "exploding-kittens",
                "ruleset_id": "en-2017",
                "answer_mode": "official_only",
            },
            "question": "en-2017 attack",
            "evidence_namespace": "b",
        }
        token = rule_agent.run_rules.set(missing_preset)
        try:
            bypass = await tools["search_game_rules"].ainvoke(
                {"query": "attack", "ruleset_ids": ["en-2025"]}
            )
            assert bypass["code"] == "rule_scope_already_pinned"
            unavailable = await tools["search_game_rules"].ainvoke(
                {"query": "attack", "ruleset_ids": ["en-2017"]}
            )
            assert unavailable["code"] == "ruleset_unavailable"
        finally:
            rule_agent.run_rules.reset(token)

    asyncio.run(scenario())
