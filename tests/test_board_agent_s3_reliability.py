"""Stage S3 reliability tests: heartbeats, deadlines, conflicts, sanitization, metrics."""

import asyncio
import json
import logging

import httpx
import pytest
from test_board_agent_http import PATH, body, endpoint, events, navigation_stream, resume
from test_board_agent_runtime import model_stream

from app_data_service.modules.board_game_agent import agent_http, rule_agent, rule_search
from app_data_service.modules.board_game_agent.citation_text import (
    CitationTextSanitizerBuffer,
    sanitize_citation_text,
)


def _slow_stream(chunks, *, delay: float):
    class _DelayedByteStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.sleep(delay)
            response = model_stream(chunks)
            response.read()
            yield response.content

    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=_DelayedByteStream(),
    )


def _never_ending_stream(started: asyncio.Event, cancelled: asyncio.Event):
    class _HangingByteStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
            yield b""

    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=_HangingByteStream(),
    )


# ---------------------------------------------------------------------------
# Bugs 01 & 12: Server-side citation sanitization & emit/recovery/replay parity
# ---------------------------------------------------------------------------


def test_server_citation_sanitizer_matches_contract_and_arbitrary_splits():
    raw = (
        "攻击牌的基本效果是跳过摸牌并让下家连走两回合。"
        "\ue200cite\ue202E9f3a1b2c4d01\ue202E9f3a1b2c4d02\ue201 "
        "也可参考 [[E01, E02]] 与 [E03] 或 [W01] 及 [turn0search0]。\n"
        "普通方括号 [2人局] 与 [攻击牌]、链接 [E01](https://example.org/r)、"
        "引用链接 [E02][ref]、行内代码 `[E01]` 都应保留。\n"
        "```text\n"
        "[E01] [[E02]] \ue200cite\ue202E03\ue201\n"
        "```\n"
        "[E01]: https://example.org/ref"
    )
    expected = (
        "攻击牌的基本效果是跳过摸牌并让下家连走两回合。"
        " 也可参考 与 或 及。\n"
        "普通方括号 [2人局] 与 [攻击牌]、链接 [E01](https://example.org/r)、"
        "引用链接 [E02][ref]、行内代码 `[E01]` 都应保留。\n"
        "```text\n"
        "[E01] [[E02]] \ue200cite\ue202E03\ue201\n"
        "```\n"
        "[E01]: https://example.org/ref"
    )
    full = sanitize_citation_text(raw)
    assert full == expected
    assert sanitize_citation_text(full) == expected  # idempotent

    # Split at every single character boundary -> exact same output.
    buf = CitationTextSanitizerBuffer()
    streamed = "".join(buf.add(ch) for ch in raw) + buf.finish()
    assert streamed == expected

    # Split at every two-character boundary.
    buf2 = CitationTextSanitizerBuffer()
    streamed2 = "".join(buf2.add(raw[i : i + 2]) for i in range(0, len(raw), 2)) + buf2.finish()
    assert streamed2 == expected


def test_server_sanitizes_buffered_rule_answer_recovery_and_replay_identically(monkeypatch):
    def fixture(*_):
        return {
            "revision": 7,
            "groups": [{"id": "first/base", "ruleset_id": "first", "expansion_ids": []}],
            "official_matches": [
                {
                    "evidenceId": "E01",
                    "evidenceIds": ["E01"],
                    "chunkId": "c1",
                    "content": "Attack skips draw.",
                    "group": "first/base",
                }
            ],
            "community_matches": [],
            "web_matches": [],
            "related_notes": [],
            "potential_conflicts": [],
            "citations": [
                {
                    "evidenceId": "E01",
                    "sourceAuthority": "official",
                    "publicationRevision": 7,
                    "group": "first/base",
                    "rulesetId": "first",
                    "title": "Rulebook",
                }
            ],
        }

    monkeypatch.setattr(rule_search, "search", fixture)
    monkeypatch.setattr(rule_search, "pin_revision", lambda _: 7)
    monkeypatch.setattr(rule_search, "revalidate_citations", lambda *_: True)

    calls = []
    chosen = []

    def provider(request):
        payload = json.loads(request.content)
        calls.append(payload)
        if len(calls) == 1:
            return model_stream({"query": "attack"}, tool="search_game_rules")
        if len(calls) == 2:
            chosen.append(
                next(
                    json.loads(item["output"])["data"]["citations"][0]["evidenceId"]
                    for item in payload["input"]
                    if item["type"] == "function_call_output"
                )
            )
            return model_stream({}, tool="open_rankings", call_id="nav_1")
        if len(calls) == 3:
            return model_stream(
                {"answer_status": "answered", "used_evidence_ids": chosen},
                tool="finalize_rule_evidence",
                call_id="fin_1",
            )
        eid = chosen[0]
        return model_stream(
            [
                f"攻击牌会让下家连走两回合。\ue200cite\ue202{eid}\ue201 保留普通标签 [2人局] 与 [{eid}](https://example.org/r)。"
            ]
        )

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, service):
            command = body("sanitized-rule", navigation=True)
            command["options"] = {"edition_id": "first"}
            events(
                await client.post(PATH, json=command, headers={"X-Correlation-Id": "corr-rule-1"})
            )
            paused = (
                await client.get(PATH + "/thread", headers={"X-Correlation-Id": "corr-rule-1"})
            ).json()
            assert paused["state"] == "waiting"
            assert paused["threadId"] == "thread"

            cont = resume("resumed-rule", paused["interrupt"]["id"])
            second = events(
                await client.post(PATH, json=cont, headers={"X-Correlation-Id": "corr-rule-1"})
            )
            emitted_text = "".join(
                e["delta"] for e in second if e["type"] == "TEXT_MESSAGE_CONTENT"
            )
            assert "\ue200" not in emitted_text
            assert "cite" not in emitted_text
            assert "[2人局]" in emitted_text
            assert f"[{chosen[0]}](https://example.org/r)" in emitted_text

            recovered = (
                await client.get(PATH + "/thread", headers={"X-Correlation-Id": "corr-rule-1"})
            ).json()
            assert recovered["threadId"] == "thread"
            assert recovered["text"] == emitted_text
            assert recovered["usedEvidenceIds"] == chosen
            assert len(recovered["citations"]) == 1

            replayed = events(
                await client.post(PATH, json=cont, headers={"X-Correlation-Id": "corr-rule-1"})
            )
            replayed_text = "".join(
                e["delta"] for e in replayed if e["type"] == "TEXT_MESSAGE_CONTENT"
            )
            assert replayed_text == emitted_text

            # Verify Bug 17 metrics covered buffered, recover, and replay paths.
            modes = [m["delivery_mode"] for m in service.recent_metrics]
            assert "buffered" in modes
            assert "recover" in modes
            assert "replay" in modes
            buffered_completed = next(
                m
                for m in service.recent_metrics
                if m["delivery_mode"] == "buffered" and m["status"] == "ok"
            )
            assert buffered_completed["correlation_id"] == "corr-rule-1"
            assert buffered_completed["first_text_ms"] is not None
            assert buffered_completed["first_text_missing_reason"] is None
            assert buffered_completed["body_len"] == len(emitted_text)

    asyncio.run(scenario())


def test_server_sanitizes_streaming_deltas_split_across_chunks(monkeypatch):
    def provider(_request):
        return model_stream(
            [
                "结论如下：\ue200ci",
                "te\ue202E01\ue201",
                " 同时参考 [[E",
                "01, E02]] 和 [普通标注]。",
            ]
        )

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, _):
            stream = events(await client.post(PATH, json=body("stream-clean")))
            emitted = "".join(e["delta"] for e in stream if e["type"] == "TEXT_MESSAGE_CONTENT")
            assert emitted == "结论如下： 同时参考 和 [普通标注]。"
            recovered = (await client.get(PATH + "/thread")).json()
            assert recovered["text"] == emitted

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Bug 08: SSE heartbeats, independent disable, absolute turn deadlines,
# upstream timeout diagnostics, idempotent cancel & permissions
# ---------------------------------------------------------------------------


def test_sse_heartbeat_keeps_slow_stream_alive_and_can_be_disabled(monkeypatch):
    monkeypatch.setattr(agent_http, "SSE_HEARTBEAT_SECONDS", 0.05)

    async def scenario():
        async with endpoint(monkeypatch, lambda _: _slow_stream(["Done."], delay=0.18)) as (
            client,
            service,
        ):
            raw = await client.post(
                PATH, json=body("slow-hb"), headers={"X-Correlation-Id": "hb-1"}
            )
            assert raw.status_code == 200
            assert raw.headers.get("x-accel-buffering") == "no"
            assert ": heartbeat" in raw.text
            parsed = events(raw)
            assert parsed[-1]["type"] == "RUN_FINISHED"
            assert (
                "".join(e["delta"] for e in parsed if e["type"] == "TEXT_MESSAGE_CONTENT")
                == "Done."
            )
            metric = service.recent_metrics[-1]
            assert metric["correlation_id"] == "hb-1"
            assert metric["heartbeats"] >= 2
            assert metric["first_text_ms"] is not None
            assert metric["first_text_ms"] >= 100

        # Independently disabling heartbeat emits zero comment lines.
        monkeypatch.setattr(agent_http, "SSE_HEARTBEAT_SECONDS", 0.0)
        async with endpoint(monkeypatch, lambda _: _slow_stream(["Quiet."], delay=0.12)) as (
            client,
            service,
        ):
            raw = await client.post(PATH, json=body("no-hb", thread="no-hb-thread"))
            assert raw.status_code == 200
            assert ": heartbeat" not in raw.text
            assert service.recent_metrics[-1]["heartbeats"] == 0

    asyncio.run(scenario())


def test_heartbeats_never_extend_run_or_turn_deadline(monkeypatch):
    started = asyncio.Event()
    cancelled = asyncio.Event()
    monkeypatch.setattr(agent_http, "SSE_HEARTBEAT_SECONDS", 0.04)
    monkeypatch.setattr(agent_http, "RUN_TIMEOUT_SECONDS", 0.18)

    async def scenario():
        async with endpoint(monkeypatch, lambda _: _never_ending_stream(started, cancelled)) as (
            client,
            service,
        ):
            raw = await client.post(PATH, json=body("hb-timeout", thread="hb-deadline"))
            assert ": heartbeat" in raw.text
            parsed = events(raw)
            assert parsed[-1]["type"] == "RUN_ERROR"
            assert parsed[-1]["code"] == "agent_timeout"
            metric = service.recent_metrics[-1]
            assert metric["error_category"] == "run_timeout"
            assert metric["first_text_ms"] is None
            assert metric["first_text_missing_reason"] == "timeout_before_text"
            assert metric["heartbeats"] >= 2

    asyncio.run(scenario())


def test_resume_honors_remaining_turn_deadline_with_commit_reserve(monkeypatch):
    monkeypatch.setattr(agent_http, "TURN_TIMEOUT_SECONDS", 10.0)
    monkeypatch.setattr(agent_http, "COMMIT_RESERVE_SECONDS", 2.0)
    monkeypatch.setattr(agent_http, "RUN_TIMEOUT_SECONDS", 150.0)

    calls = []

    def provider(request):
        calls.append(1)
        return navigation_stream()

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, service):
            first = events(await client.post(PATH, json=body("turn-budget", navigation=True)))
            interrupt_id = first[-1]["outcome"]["interrupts"][0]["id"]
            # Simulate 9 seconds elapsed since turn_started -> remaining - reserve <= 0.
            service.threads["thread"].turn_started -= 9.0
            resumed = events(await client.post(PATH, json=resume("late-resume", interrupt_id)))
            assert resumed[-1]["type"] == "RUN_ERROR"
            assert resumed[-1]["code"] == "agent_timeout"
            # Must NOT call the upstream model once turn budget is exhausted!
            assert len(calls) == 1

    asyncio.run(scenario())


def test_upstream_read_timeout_diagnosed_distinctly_from_run_timeout(monkeypatch):
    def provider(_request):
        raise httpx.ReadTimeout("upstream read stalled")

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, service):
            parsed = events(await client.post(PATH, json=body("up-timeout", thread="up-t")))
            assert parsed[-1]["type"] == "RUN_ERROR"
            assert parsed[-1]["code"] == "agent_timeout"
            metric = service.recent_metrics[-1]
            assert metric["status"] == "agent_timeout"
            assert metric["error_category"] == "upstream_timeout"
            assert metric["first_text_ms"] is None
            assert metric["first_text_missing_reason"] == "timeout_before_text"

    asyncio.run(scenario())


def test_idempotent_cancel_and_foreign_permission_rejection(monkeypatch):
    async def scenario():
        async with endpoint(monkeypatch, lambda _: navigation_stream()) as (client, service):
            paused = events(await client.post(PATH, json=body("cancel-me", navigation=True)))
            assert paused[-1]["outcome"]["type"] == "interrupt"
            # Foreign user cannot cancel or inspect thread.
            assert (
                await client.post(
                    PATH + "/thread/runs/cancel-me/cancel", headers={"authorization": "bob"}
                )
            ).status_code == 404
            assert (
                await client.get(PATH + "/thread", headers={"authorization": "bob"})
            ).status_code == 404
            # Owner cancel succeeds, and duplicate cancel is idempotent (204).
            assert (await client.post(PATH + "/thread/runs/cancel-me/cancel")).status_code == 204
            assert (await client.post(PATH + "/thread/runs/cancel-me/cancel")).status_code == 204
            # Unknown run still returns 409.
            assert (await client.post(PATH + "/thread/runs/unknown-run/cancel")).status_code == 409
            # Legacy checkpoint restore without turn_started / cancelled_runs works.
            legacy = service.threads["thread"].snapshot()
            legacy.pop("turn_started", None)
            legacy.pop("cancelled_runs", None)
            restored = agent_http.Thread.restore(legacy)
            assert restored.turn_started == 0.0
            assert restored.cancelled_runs == set()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Bug 15: Conflict ruling validation (all 8 cases + repair + zero leakage)
# ---------------------------------------------------------------------------


def _conflict_search_payload(
    *,
    group="en-2025/ruling",
    ruleset="en-2025",
    include_override_conflict=True,
    include_note_conflict=False,
    errata_supersedes=False,
    cross_printing_diff=False,
    second_group_conflict=False,
):
    official = [
        {
            "evidenceId": "E01",
            "evidenceIds": ["E01", "E02"],
            "chunkId": "side_a",
            "content": "Passage A says take 2 turns.",
            "group": group,
            "overridesChunkIds": ["base_attack"] if include_override_conflict else [],
        },
        {
            "evidenceId": "E03",
            "evidenceIds": ["E03"],
            "chunkId": "side_b",
            "content": "Passage B says take 1 turn.",
            "group": group,
            "overridesChunkIds": ["base_attack"] if include_override_conflict else [],
        },
        {
            "evidenceId": "E04",
            "evidenceIds": ["E04"],
            "chunkId": "unrelated_setup",
            "content": "Deal 7 cards at setup.",
            "group": group,
            "overridesChunkIds": [],
        },
    ]
    citations = [
        {
            "evidenceId": "E01",
            "sourceAuthority": "official",
            "publicationRevision": 7,
            "group": group,
            "rulesetId": ruleset,
            "title": "Rulebook p.2",
        },
        {
            "evidenceId": "E02",
            "sourceAuthority": "official",
            "publicationRevision": 7,
            "group": group,
            "rulesetId": ruleset,
            "title": "Rulebook card text",
        },
        {
            "evidenceId": "E03",
            "sourceAuthority": "official",
            "publicationRevision": 7,
            "group": group,
            "rulesetId": "en-2022" if cross_printing_diff else ruleset,
            "title": "Rulebook p.5",
        },
        {
            "evidenceId": "E04",
            "sourceAuthority": "official",
            "publicationRevision": 7,
            "group": group,
            "rulesetId": ruleset,
            "title": "Setup p.1",
        },
    ]
    if errata_supersedes:
        official.append(
            {
                "evidenceId": "E05",
                "evidenceIds": ["E05"],
                "chunkId": "errata_fix",
                "content": "Official errata supersedes side_b.",
                "group": group,
                "overridesChunkIds": ["side_b"],
            }
        )
        citations.append(
            {
                "evidenceId": "E05",
                "sourceAuthority": "official",
                "publicationRevision": 7,
                "group": group,
                "rulesetId": ruleset,
                "title": "Official Errata",
            }
        )

    related_notes = []
    if include_note_conflict:
        related_notes.append(
            {
                "noteId": "note_conflict_1",
                "kind": "diff" if cross_printing_diff else "conflict",
                "summary": "Contradictory passages",
                "detail": "side_a vs side_b",
                "evidenceIds": ["E01", "E03"],
                "chunkIds": ["side_a", "side_b"],
                "group": group,
                "resolved": errata_supersedes,
            }
        )

    potential_conflicts = []
    if include_override_conflict and not errata_supersedes:
        potential_conflicts.append(
            {
                "targetChunkId": "base_attack",
                "candidateChunkIds": ["side_a", "side_b"],
                "group": group,
            }
        )

    groups = [{"id": group, "ruleset_id": ruleset, "expansion_ids": []}]
    if second_group_conflict:
        groups.append({"id": "en-2025/exp_x", "ruleset_id": ruleset, "expansion_ids": ["exp_x"]})
        official.extend(
            [
                {
                    "evidenceId": "E06",
                    "evidenceIds": ["E06"],
                    "chunkId": "exp_a",
                    "content": "Exp A",
                    "group": "en-2025/exp_x",
                    "overridesChunkIds": ["t2"],
                },
                {
                    "evidenceId": "E07",
                    "evidenceIds": ["E07"],
                    "chunkId": "exp_b",
                    "content": "Exp B",
                    "group": "en-2025/exp_x",
                    "overridesChunkIds": ["t2"],
                },
            ]
        )
        citations.extend(
            [
                {
                    "evidenceId": "E06",
                    "sourceAuthority": "official",
                    "publicationRevision": 7,
                    "group": "en-2025/exp_x",
                    "rulesetId": ruleset,
                    "title": "Exp A",
                },
                {
                    "evidenceId": "E07",
                    "sourceAuthority": "official",
                    "publicationRevision": 7,
                    "group": "en-2025/exp_x",
                    "rulesetId": ruleset,
                    "title": "Exp B",
                },
            ]
        )
        potential_conflicts.append(
            {
                "targetChunkId": "t2",
                "candidateChunkIds": ["exp_a", "exp_b"],
                "group": "en-2025/exp_x",
            }
        )

    return {
        "revision": 7,
        "groups": groups,
        "official_matches": official,
        "community_matches": [],
        "web_matches": [],
        "related_notes": related_notes,
        "potential_conflicts": potential_conflicts,
        "citations": citations,
    }


def _make_turn(payload, *, active_groups=None):
    turn = {
        "options": {"edition_id": "exploding-kittens", "answer_mode": "official_only"},
        "required": True,
        "scope": {"publication_revision": 7},
        "groups": active_groups if active_groups is not None else payload["groups"],
        "evidence_namespace": "a1b2c3d4e5",
    }
    rule_agent._register(turn, payload)
    return turn


def test_bug15_all_conflict_validation_cases():
    # 1. Same-printing contradiction (override conflict): single-side `answered` MUST be rejected!
    p1 = _conflict_search_payload(include_override_conflict=True)
    t1 = _make_turn(p1)
    ea1 = p1["official_matches"][0]["evidenceIds"][0]
    eb = p1["official_matches"][1]["evidenceIds"][0]
    rejected = rule_agent.finalize(t1, "answered", [ea1])
    assert rejected["status"] == "failed" and rejected["code"] == "invalid_rule_evidence"
    # No evidence IDs or private chunk names leaked in error payload.
    assert rejected["data"] == {}
    assert t1["repair_used"] is True

    # 2. Repair rewrite to `conflict` covering BOTH sides succeeds!
    repaired = rule_agent.finalize(t1, "conflict", [ea1, eb])
    assert repaired["status"] == "succeeded"
    assert repaired["data"]["answerStatus"] == "conflict"
    assert repaired["data"]["usedEvidenceIds"] == [ea1, eb]

    # 3. Same-printing `related_notes` (`conflict`) also rejects single-side `answered`.
    p_note = _conflict_search_payload(include_override_conflict=False, include_note_conflict=True)
    t_note = _make_turn(p_note)
    n_ea1, n_ea2 = p_note["official_matches"][0]["evidenceIds"]
    assert rule_agent.finalize(t_note, "answered", [n_ea1])["code"] == "invalid_rule_evidence"
    # 4. Two citations from the SAME side cannot pass `conflict`!
    assert (
        rule_agent.finalize(t_note, "conflict", [n_ea1, n_ea2])["code"]
        == "rule_evidence_validation_failed"
    )
    assert t_note["error"] == "rule_evidence_validation_failed"

    # Fresh turn: two same-side cards rejected on 1st try, then valid both sides passes.
    p_same = _conflict_search_payload(include_override_conflict=True)
    t_same = _make_turn(p_same)
    s_ea1, s_ea2 = p_same["official_matches"][0]["evidenceIds"]
    s_eb = p_same["official_matches"][1]["evidenceIds"][0]
    assert (
        rule_agent.finalize(t_same, "conflict", [s_ea1, s_ea2])["code"] == "invalid_rule_evidence"
    )
    assert (
        rule_agent.finalize(t_same, "conflict", [s_ea1, s_eb])["code"] == "rule_evidence_finalized"
    )

    # 5. Cross-printing difference (diff / distinct rulesetId) is NOT forced into conflict.
    p_diff = _conflict_search_payload(
        include_override_conflict=False, include_note_conflict=True, cross_printing_diff=True
    )
    t_diff = _make_turn(p_diff)
    d_ea1 = p_diff["official_matches"][0]["evidenceIds"][0]
    assert rule_agent.finalize(t_diff, "answered", [d_ea1])["code"] == "rule_evidence_finalized"

    # 6. Disabled expansion group: conflict outside active groups is ignored.
    p_exp = _conflict_search_payload(include_override_conflict=False, second_group_conflict=True)
    t_exp = _make_turn(p_exp, active_groups=[p_exp["groups"][0]])
    exp_ex = p_exp["official_matches"][2]["evidenceIds"][0]
    assert rule_agent.finalize(t_exp, "answered", [exp_ex])["code"] == "rule_evidence_finalized"

    # 7. Unrelated chapter conflict: ruling cites unrelated `ex` -> ALLOWED.
    p_unrel = _conflict_search_payload(include_override_conflict=True)
    t_unrel = _make_turn(p_unrel)
    u_ex = p_unrel["official_matches"][2]["evidenceIds"][0]
    assert rule_agent.finalize(t_unrel, "answered", [u_ex])["code"] == "rule_evidence_finalized"

    # 8. Old printing superseded by official errata -> conflict resolved -> `answered` ALLOWED!
    p_errata = _conflict_search_payload(
        include_override_conflict=False, include_note_conflict=True, errata_supersedes=True
    )
    t_errata = _make_turn(p_errata)
    e_fix = p_errata["official_matches"][3]["evidenceIds"][0]
    assert rule_agent.finalize(t_errata, "answered", [e_fix])["code"] == "rule_evidence_finalized"


def test_bug15_http_end_to_end_repair_and_exhaustion_with_recovery_parity(monkeypatch):
    monkeypatch.setattr(rule_search, "pin_revision", lambda _: 7)
    monkeypatch.setattr(rule_search, "revalidate_citations", lambda *_: True)
    monkeypatch.setattr(
        rule_search,
        "search",
        lambda *_: _conflict_search_payload(include_override_conflict=True),
    )

    # Scenario A: model tries single-side `answered`, gets rejected, repairs to `conflict`.
    calls_a = []
    eids_a = []

    def provider_a(request):
        payload = json.loads(request.content)
        calls_a.append(payload)
        if len(calls_a) == 1:
            return model_stream({"query": "attack conflict"}, tool="search_game_rules")
        if len(calls_a) == 2:
            data = json.loads(
                next(i["output"] for i in payload["input"] if i["type"] == "function_call_output")
            )["data"]
            eids_a.append(data["official_matches"][0]["evidenceIds"][0])
            eids_a.append(data["official_matches"][1]["evidenceIds"][0])
            return model_stream(
                {"answer_status": "answered", "used_evidence_ids": [eids_a[0]]},
                tool="finalize_rule_evidence",
                call_id="fin_try_1",
            )
        if len(calls_a) == 3:
            return model_stream(
                {"answer_status": "conflict", "used_evidence_ids": [eids_a[0], eids_a[1]]},
                tool="finalize_rule_evidence",
                call_id="fin_try_2",
            )
        return model_stream(["两处同印次条文存在冲突，分别陈述如下。"])

    # Scenario B: model insists on single-side `answered` -> repair exhausted -> safe fallback.
    calls_b = []
    eids_b = []

    def provider_b(request):
        payload = json.loads(request.content)
        calls_b.append(payload)
        if len(calls_b) == 1:
            return model_stream({"query": "attack conflict"}, tool="search_game_rules")
        if len(calls_b) == 2:
            data = json.loads(
                next(i["output"] for i in payload["input"] if i["type"] == "function_call_output")
            )["data"]
            eids_b.append(data["official_matches"][0]["evidenceIds"][0])
            return model_stream(
                {"answer_status": "answered", "used_evidence_ids": [eids_b[0]]},
                tool="finalize_rule_evidence",
                call_id="fin_bad_1",
            )
        if len(calls_b) == 3:
            return model_stream(
                {"answer_status": "answered", "used_evidence_ids": [eids_b[0]]},
                tool="finalize_rule_evidence",
                call_id="fin_bad_2",
            )
        return model_stream(["不该输出的确定性裁定"])

    async def scenario():
        async with endpoint(monkeypatch, provider_a) as (client, service):
            cmd = body("conflict-repair", thread="t-repair")
            cmd["options"] = {"edition_id": "exploding-kittens"}
            stream = events(await client.post(PATH, json=cmd))
            assert stream[-1]["type"] == "RUN_FINISHED"
            status = (await client.get(PATH + "/t-repair")).json()
            assert status["answerStatus"] == "conflict"
            assert status["publicationRevision"] == 7
            assert status["usedEvidenceIds"] == eids_a
            assert len(status["citations"]) == 2
            assert service.recent_metrics[-2]["retries"] == 1
            # Repair call (calls_a[2]) must restrict tools to finalize_rule_evidence without
            # specifying tool_choice (incompatible with always-thinking models such as k3.2-flash).
            assert [tool["name"] for tool in calls_a[2]["tools"]] == ["finalize_rule_evidence"]
            assert calls_a[2].get("tool_choice") in (None, "auto")

        async with endpoint(monkeypatch, provider_b) as (client, _):
            cmd = body("conflict-exhaust", thread="t-exhaust")
            cmd["options"] = {"edition_id": "exploding-kittens"}
            stream = events(await client.post(PATH, json=cmd))
            assert stream[-1]["type"] == "RUN_FINISHED"
            emitted = "".join(e["delta"] for e in stream if e["type"] == "TEXT_MESSAGE_CONTENT")
            assert "不该输出的确定性裁定" not in emitted
            assert "规则依据校验失败" in emitted
            status = (await client.get(PATH + "/t-exhaust")).json()
            assert status["answerStatus"] is None
            assert status["citations"] == []
            assert status["evidenceError"] == "rule_evidence_validation_failed"

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Bug 17: Anonymous metrics across all 5 turn shapes, zero secret/prompt leak
# ---------------------------------------------------------------------------


def test_bug17_metrics_cover_cancel_before_text_and_never_leak_prompts_or_secrets(
    monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    started = asyncio.Event()
    cancelled = asyncio.Event()
    secret_prompt = "SECRET_PROMPT_DO_NOT_LOG_98765"

    async def scenario():
        async with endpoint(monkeypatch, lambda _: _never_ending_stream(started, cancelled)) as (
            client,
            service,
        ):
            req = body("cancel-before-text", thread="t-cancel-m")
            req["messages"][0]["content"] = secret_prompt
            async with client.stream(
                "POST",
                PATH,
                json=req,
                headers={"X-Correlation-Id": "corr-cancel-1"},
            ) as response:
                assert response.status_code == 200
                await asyncio.wait_for(started.wait(), 4)
                assert (
                    await client.post(PATH + "/t-cancel-m/runs/cancel-before-text/cancel")
                ).status_code == 204
                await asyncio.wait_for(cancelled.wait(), 4)
            # Wait briefly for release/finally to append metrics.
            for _ in range(40):
                if service.recent_metrics:
                    break
                await asyncio.sleep(0.02)
            metric = service.recent_metrics[-1]
            assert metric["correlation_id"] == "corr-cancel-1"
            assert metric["status"] == "cancelled"
            assert metric["error_category"] == "user_cancelled"
            assert metric["first_text_ms"] is None
            assert metric["first_text_missing_reason"] == "cancelled_before_text"
            assert metric["body_len"] == 0
            assert secret_prompt not in json.dumps(metric, ensure_ascii=False)
            assert secret_prompt not in caplog.text

    asyncio.run(scenario())


def test_model_retries_only_transient_errors_and_reports_safe_reason(monkeypatch):
    from app_data_service.modules.board_game_agent import agent_runtime

    monkeypatch.setattr(agent_runtime, "_retry_delay", lambda *_: 0.01)
    calls = []

    def provider(_request):
        calls.append(1)
        if len(calls) == 3:
            return model_stream(["Recovered"])
        status = 401 if len(calls) == 4 else 503
        return httpx.Response(status, json={"error": {"message": "private diagnostics"}})

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, _):
            parsed = events(await client.post(PATH, json=body("retry", thread="retry1")))
            assert parsed[-1]["type"] == "RUN_FINISHED"
            assert [e["value"]["attempt"] for e in parsed if e.get("name") == "model_retry"] == [
                1,
                2,
            ]
            denied = events(await client.post(PATH, json=body("denied", thread="retry2")))
            assert denied[-1]["reason"] == "http_401"
            assert len(calls) == 4
            exhausted = events(await client.post(PATH, json=body("fail", thread="retry3")))
            assert exhausted[-1]["reason"] == "http_503"
            assert len(calls) == 9
            assert "private diagnostics" not in str([parsed, denied, exhausted])

    asyncio.run(scenario())


def test_retry_preserves_timeout_and_handles_missing_headers_and_stream_codes(monkeypatch):
    from openai import APIError

    from app_data_service.modules.board_game_agent import agent_runtime

    # Bug B: response.headers being None must not crash _retry_delay
    class _FakeResponse:
        headers = None

    class _FakeError:
        response = _FakeResponse()

    delay = agent_runtime._retry_delay(_FakeError(), 0)
    assert 0.2 <= delay <= 0.3

    # Bug C: transient API error codes without HTTP status are retried
    stream_err = APIError(
        "server busy", httpx.Request("POST", "https://example.invalid"), body=None
    )
    stream_err.code = "server_error"
    assert agent_runtime._model_failure(stream_err) == ("server_error", True)
    rate_err = APIError("rate limit", httpx.Request("POST", "https://example.invalid"), body=None)
    rate_err.code = "rate_limit_exceeded"
    assert agent_runtime._model_failure(rate_err) == ("rate_limit_exceeded", True)

    # Bug A: upstream_timeout when retry delay exceeds remaining deadline stays UpstreamTimeoutError
    monkeypatch.setattr(agent_runtime, "_retry_delay", lambda *_: 10.0)
    metrics = {"retry_queue": asyncio.Queue(), "deadline": agent_runtime.monotonic() + 1.0}
    token = agent_runtime.run_metrics.set(metrics)
    try:

        async def fail_timeout():
            raise httpx.ReadTimeout("timed out")

        with pytest.raises(agent_runtime.UpstreamTimeoutError):
            asyncio.run(agent_runtime._invoke_model_with_stop(fail_timeout, "test-model"))
        assert metrics["error_category"] == "upstream_timeout"
        assert metrics["failure_reason"] == "upstream_timeout"
    finally:
        agent_runtime.run_metrics.reset(token)


@pytest.mark.parametrize(
    "frame",
    [
        {"type": "error", "code": "server_error", "message": "private diagnostics"},
        {
            "type": "response.failed",
            "response": {"error": {"code": "server_error", "message": "private diagnostics"}},
        },
    ],
)
def test_responses_stream_failure_retry_before_output(monkeypatch, frame):
    from app_data_service.modules.board_game_agent import agent_runtime

    monkeypatch.setattr(agent_runtime, "_retry_delay", lambda *_: 0.01)
    calls = []

    def provider(request):
        calls.append(1)
        if len(calls) == 2:
            return model_stream(["recovered"])
        prefix = (
            ""
            if len(calls) == 1
            else model_stream(["partial output. "]).text.split("data: [DONE]")[0]
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text=prefix + "data: " + json.dumps(frame) + "\n\ndata: [DONE]\n\n",
        )

    async def scenario():
        async with endpoint(monkeypatch, provider) as (client, _):
            first = events(await client.post(PATH, json=body("r1")))
            assert first[-1]["type"] == "RUN_FINISHED"
            assert [e["value"]["reason"] for e in first if e.get("name") == "model_retry"] == [
                "server_error"
            ]
            partial = events(await client.post(PATH, json=body("r2", thread="second")))
            assert partial[-1]["type"] == "RUN_ERROR"
            assert len(calls) == 3
            assert "private diagnostics" not in str([first, partial])

    asyncio.run(scenario())
    assert agent_runtime._model_failure(ValueError("unknown: server_error: busy")) == (
        "upstream_response",
        False,
    )


def test_printing_preflight_reports_storage_failure_and_releases_thread(monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError

    def fail(*_):
        raise SQLAlchemyError("private database details")

    monkeypatch.setattr(agent_http, "check_ruleset_unavailable", fail)

    async def scenario():
        async with endpoint(monkeypatch, lambda _: model_stream(["ok"])) as (client, service):
            service.engine = object()
            for run in ("r1", "r2"):
                command = body(run)
                command["options"].update(edition_id="first", ruleset_id="first")
                parsed = events(await client.post(PATH, json=command))
                assert [e["type"] for e in parsed] == ["RUN_STARTED", "RUN_ERROR"]
                assert parsed[-1]["reason"] == "storage_error"
                assert "private database" not in str(parsed)

    asyncio.run(scenario())
