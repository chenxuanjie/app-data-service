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
            result = await tools["get_rule_toc"].ainvoke({"edition_id": "first"})
            assert result["code"] == "rules_unavailable"
            web = await tools["web_search_rules"].ainvoke({"game_title": "first", "query": "setup"})
            assert (web["status"] == "succeeded") is allowed
            if allowed:
                assert web["data"]["citations"][0]["sourceType"] == "web_search"
                assert "last_failure" not in turn
        finally:
            rule_agent.run_rules.reset(token)

    asyncio.run(scenario())
