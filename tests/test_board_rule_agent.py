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
                model="test-model",
            )

    result = asyncio.run(scenario())
    assert len(calls) == 1
    assert calls[0]["tools"] == [{"type": "web_search"}] and calls[0]["store"] is False
    assert "tool_choice" not in calls[0]
    assert calls[0]["reasoning"] == {"effort": "low"}
    if stage == "completed":
        assert result == ("Referenced ruling", [("https://example.org/ruling", "Ruling")])
    else:
        assert result is None


@pytest.mark.parametrize("preset,allowed", [(None, True), ("missing", False)])
def test_smart_missing_library_web_scope(monkeypatch, preset, allowed):
    def missing(*args):
        raise rule_agent.rules.RuleSearchError("rules_unavailable", 404)

    async def confirmed(*args, **kwargs):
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
    assert "before searching" not in tools["get_rule_toc"].description.lower()
    assert "primary" in tools["search_game_rules"].description.lower()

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


def test_web_search_compat_fallback_text_urls_and_toggle(monkeypatch):
    def sse(frames):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text="".join("data: " + json.dumps(frame) + "\n\n" for frame in frames),
        )

    async def scenario():
        # 1. HTTP 400 on web_search falls back once to web_search_preview,
        #    and extracts https URLs from text when annotations are stripped.
        calls = []

        def fallback_respond(request):
            payload = json.loads(request.content)
            calls.append(payload["tools"][0]["type"])
            if len(calls) == 1:
                return httpx.Response(400, json={"error": "unsupported_tool"})
            return sse(
                [
                    {
                        "type": "response.output_text.delta",
                        "delta": (
                            "See [Publisher FAQ](https://example.org/faq) and "
                            "https://boardgamegeek.com/thread/2923005. "
                            "Ignore http://insecure.invalid/page and https://user:pw@bad.invalid/x."
                        ),
                    },
                    {"type": "response.web_search_call.completed"},
                    {"type": "response.completed", "response": {"status": "completed"}},
                ]
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(fallback_respond)) as client:
            found = await rule_agent.fetch_web_evidence(
                client,
                ProviderSettings("fixture", "https://provider.invalid/v1"),
                "cabo",
                "kamikaze",
                model="test-model",
            )
        assert calls == ["web_search", "web_search_preview"]
        assert found is not None
        assert found[1] == [
            ("https://example.org/faq", "Publisher FAQ"),
            ("https://boardgamegeek.com/thread/2923005", "boardgamegeek.com"),
        ]

        # 2. HTTP 500 does not retry with web_search_preview.
        server_errors = []

        def error_respond(request):
            server_errors.append(json.loads(request.content)["tools"][0]["type"])
            return httpx.Response(500)

        async with httpx.AsyncClient(transport=httpx.MockTransport(error_respond)) as client:
            failed = await rule_agent.fetch_web_evidence(
                client,
                ProviderSettings("fixture", "https://provider.invalid/v1"),
                "cabo",
                "kamikaze",
                model="test-model",
            )
        assert server_errors == ["web_search"]
        assert failed is None

        # 3. Text URLs are never trusted when no web_search_call completed.
        def unsearched_respond(_):
            return sse(
                [
                    {
                        "type": "response.output_text.delta",
                        "delta": "Claimed link https://example.org/unsearched",
                    },
                    {"type": "response.completed", "response": {"status": "completed"}},
                ]
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(unsearched_respond)) as client:
            rejected = await rule_agent.fetch_web_evidence(
                client,
                ProviderSettings("fixture", "https://provider.invalid/v1"),
                "cabo",
                "kamikaze",
                model="test-model",
            )
        assert rejected is None

        # 4. Explicit env toggle disables web_search without calling upstream.
        called = []
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: called.append(1) or httpx.Response(200))
        ) as client:
            disabled = await rule_agent.fetch_web_evidence(
                client,
                ProviderSettings(
                    "fixture", "https://provider.invalid/v1", web_search_enabled=False
                ),
                "cabo",
                "kamikaze",
                model="test-model",
            )
        assert disabled is None and not called

        monkeypatch.setenv("APP_DATA_AI_WEB_SEARCH_ENABLED", "false")
        tools = {item.name: item for item in rule_agent.create_rule_tools(None)}
        turn = {
            "options": {"edition_id": "cabo", "answer_mode": "smart_supplement"},
            "scope": {"edition_id": "cabo", "publication_revision": 1},
            "groups": [{"id": "en-2019/ruling", "ruleset_id": "en-2019", "expansion_ids": []}],
            "question": "kamikaze",
            "evidence_namespace": "d",
        }
        token = rule_agent.run_rules.set(turn)
        try:
            receipt = await tools["web_search_rules"].ainvoke(
                {"game_title": "cabo", "query": "kamikaze"}
            )
            assert receipt["code"] == "web_search_unavailable"
        finally:
            rule_agent.run_rules.reset(token)

    asyncio.run(scenario())


def test_finalize_builds_verified_passages_without_mutating_citations():
    from app_data_service.modules.board_game_agent.agent_runtime import _build_system_message

    scoring = (
        "通常将自己面前的剩余牌点数相加。"
        "喊 CABO 者如果自己的和最低或并列最低，该轮记零，否则按照牌面总点数加十分。"
        "每轮得分会加入各自累计总分。"
        "特殊组合另见 Kamikaze 条款。"
    )
    candidate = {
        "sourceAuthority": "official",
        "group": "g",
        "publicationRevision": 2,
        "page": 1,
        "title": "本轮分数",
    }
    turn = {
        "options": {"answer_mode": "official_only"},
        "required": True,
        "scope": {"publication_revision": 2},
        "groups": [{"id": "g"}],
        "candidates": {"E1": dict(candidate), "E2": dict(candidate)},
        "candidate_texts": {"E1": scoring, "E2": scoring},
    }
    target_quote = "喊 CABO 者如果自己的和最低或并列最低，该轮记零，否则按照牌面总点数加十分。"
    final = rule_agent.finalize(
        turn,
        "answered",
        ["E1", "E2"],
        matched_quotes=[
            rule_agent.MatchedQuote(
                evidence_id="E1",
                quote=f"「{target_quote}」",
            ),
            # Hallucinated quote must not be highlighted.
            rule_agent.MatchedQuote(evidence_id="E2", quote="不存在的虚构规则句子"),
        ],
    )
    assert final["code"] == "rule_evidence_finalized"
    # Candidate citations stay identical for old clients' mapEquals checks.
    assert final["data"]["citations"][0] == {"evidenceId": "E1", **candidate}
    passages = final["data"]["passages"]
    p1 = passages["E1"]
    assert p1["match"] == target_quote
    assert p1["before"] == "通常将自己面前的剩余牌点数相加。"
    assert p1["after"] == "每轮得分会加入各自累计总分。…"
    assert p1["full"] == scoring
    p2 = passages["E2"]
    assert "match" not in p2
    assert p2["before"] == scoring

    # Final-answer system prompt forbids trailing source/page footers.
    sys_msg = _build_system_message(None, {"edition_id": "cabo"}, confirmed=final["data"])
    assert "do not append a trailing source line" in sys_msg.content


def test_register_pops_locators_and_finalize_merges_into_passages_even_without_text():
    rect_a = [{"page": 2, "x0": 0.1, "y0": 0.2, "x1": 0.8, "y1": 0.3}]
    rect_b = [{"page": 2, "x0": 0.1, "y0": 0.6, "x1": 0.8, "y1": 0.7}]
    base_cit = {
        "sourceAuthority": "official",
        "group": "g",
        "publicationRevision": 4,
        "page": 2,
        "title": "Rulebook",
    }
    turn = {
        "options": {"answer_mode": "official_only"},
        "required": True,
        "scope": {"publication_revision": 4},
        "groups": [{"id": "g"}],
        "evidence_namespace": "abcde12345",
    }
    data = {
        "official_matches": [
            {
                "evidenceId": "E01",
                "evidenceIds": ["E01"],
                "chunkId": "c1",
                "group": "g",
                "content": "Draw four cards face down.",
            },
            {
                "evidenceId": "E02",
                "evidenceIds": ["E02"],
                "chunkId": "c2",
                "group": "g",
                "content": "   ",
            },
        ],
        "community_matches": [],
        "web_matches": [],
        "related_notes": [],
        "potential_conflicts": [],
        "citations": [
            {"evidenceId": "E01", **base_cit, "rects": rect_a, "anchorText": "Draw four"},
            {"evidenceId": "E02", **base_cit, "rects": rect_b},
            {
                "evidenceId": "E03",
                **base_cit,
                "rects": [dict(rect_a[0])],
                "anchorText": "Draw four",
            },
        ],
    }
    rule_agent._register(turn, data)
    e1, e2, e3 = (c["evidenceId"] for c in data["citations"])
    assert e1 == e3
    assert e1 != e2
    for cit in data["citations"]:
        assert "rects" not in cit and "anchorText" not in cit
    for saved in turn["candidates"].values():
        assert "rects" not in saved and "anchorText" not in saved
    assert turn["candidate_locators"][e1] == {"rects": rect_a, "anchorText": "Draw four"}
    assert turn["candidate_locators"][e2] == {"rects": rect_b}
    assert e2 not in turn.get("candidate_texts", {})

    final = rule_agent.finalize(turn, "answered", [e1, e2])
    assert final["code"] == "rule_evidence_finalized"
    for cit in final["data"]["citations"]:
        assert "rects" not in cit and "anchorText" not in cit
    passages = final["data"]["passages"]
    assert passages[e1]["before"] == "Draw four cards face down."
    assert passages[e1]["rects"] == rect_a
    assert passages[e1]["anchorText"] == "Draw four"
    assert passages[e2] == {"rects": rect_b}
