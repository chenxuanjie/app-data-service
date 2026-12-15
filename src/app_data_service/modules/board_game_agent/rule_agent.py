"""Per-turn rule scope, evidence IDs, and the separate web-search request."""

import asyncio
import json
from contextvars import ContextVar
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from langchain.tools import ToolRuntime
from langchain_core.tools import tool
from pydantic import Field, ValidationError

from app_data_service.ai.provider import DEFAULT_MODEL, ProviderSettings

from . import rule_search as rules

run_rules: ContextVar[dict | None] = ContextVar("board_rule_turn", default=None)
EVIDENCE_TOOLS = frozenset(("search_game_rules", "read_rule_sections", "web_search_rules"))
FINALIZE = "finalize_rule_evidence"
RULE_TOOLS = EVIDENCE_TOOLS | {FINALIZE, "get_rule_toc"}
FINAL_STATES = Literal["answered", "insufficient", "clarify", "conflict"]
IDs = Annotated[list[str], Field(max_length=16)]
Sections = Annotated[list[str], Field(min_length=1, max_length=24)]


def failed(code, **details):
    return {"status": "failed", "code": code, "data": details}


def result(code, data):
    return {"status": "succeeded", "code": code, "data": data}


def consume_repair(turn):
    if turn.get("repair_used"):
        turn["error"] = "rule_evidence_validation_failed"
        return False
    turn["repair_used"] = True
    return True


def _register(turn, data):
    saved = turn.setdefault("candidates", {})
    id_map = {}
    for citation in data["citations"]:
        old_id = citation["evidenceId"]
        value = {k: v for k, v in citation.items() if k != "evidenceId"}
        key = next((key for key, saved_value in saved.items() if saved_value == value), None)
        if key is None:
            if len(saved) >= 200:
                raise rules.RuleSearchError("rule_evidence_budget")
            namespace = turn["evidence_namespace"]
            key = f"E{namespace}{len(saved) + 1:02}"
            saved[key] = value
        id_map[old_id] = key
        citation["evidenceId"] = key
    for field in ("official_matches", "community_matches", "web_matches", "related_notes"):
        for row in data[field]:
            if "evidenceId" in row:
                row["evidenceId"] = id_map[row["evidenceId"]]
            row["evidenceIds"] = [id_map[key] for key in row.get("evidenceIds", [])]
    for match in data["potential_conflicts"]:
        sides = [
            row["evidenceIds"]
            for row in data["official_matches"]
            if row["chunkId"] in match["candidateChunkIds"] and row["group"] == match["group"]
        ]
        if sides and sides not in turn.setdefault("conflicts", []):
            turn["conflicts"].append(sides)


def finalize(turn, status, evidence_ids):
    if not turn or not turn.get("required") or turn.get("error"):
        return failed("rule_confirmation_unavailable")
    ids = list(dict.fromkeys(evidence_ids))
    if existing := turn.get("final"):
        if existing["answerStatus"] == status and existing["usedEvidenceIds"] == ids:
            return result("rule_evidence_finalized", existing)
        return failed("rule_evidence_frozen")
    revision = (turn.get("scope") or {}).get("publication_revision")
    candidates = turn.get("candidates", {})
    mode = turn["options"].get("answer_mode", "official_only")
    groups = {group["id"] for group in turn.get("groups", [])}
    invalid = any(
        key not in candidates
        or candidates[key]["publicationRevision"] != revision
        or candidates[key]["group"] not in groups
        or mode == "official_only"
        and candidates[key]["sourceAuthority"] != "official"
        or mode != "smart_supplement"
        and candidates[key].get("sourceType") == "web_search"
        for key in ids
    )
    if status == "conflict":
        invalid |= len(ids) < 2 or any(
            any(not set(side).intersection(ids) for side in conflict)
            for conflict in turn.get("conflicts", [])
        )
    if invalid or status == "answered" and not ids:
        consume_repair(turn)
        return failed(turn.get("error", "invalid_rule_evidence"))
    finalized = {
        "answerStatus": status,
        "publicationRevision": revision,
        "usedEvidenceIds": ids,
        "citations": [{"evidenceId": key, **candidates[key]} for key in ids],
    }
    turn["final"] = finalized
    return result("rule_evidence_finalized", finalized)


async def fetch_web_evidence(client, provider, game, query):
    if not provider.key or client is None:
        return None
    checked = completed = False
    annotations = {}
    summary = []
    size = 0
    try:
        async with (
            asyncio.timeout(25),
            client.stream(
                "POST",
                provider.base_url + "/responses",
                headers={"Authorization": "Bearer " + provider.key, "Accept": "text/event-stream"},
                json={
                    "model": DEFAULT_MODEL,
                    "input": [
                        {
                            "role": "user",
                            "content": (
                                f"Find published board-game rules for {game!r} and {query!r}. "
                                "Verify the printing and expansion when specified. "
                                "Prefer primary pages, "
                                "cite the specific sources, and describe uncertainty."
                            ),
                        }
                    ],
                    "tools": [{"type": "web_search"}],
                    "tool_choice": {"type": "web_search"},
                    "stream": True,
                    "store": False,
                },
            ) as response,
        ):
            response.raise_for_status()
            async for line in response.aiter_lines():
                size += len(line.encode())
                if size > 2 * 1024 * 1024:
                    return None
                if not line.startswith("data:"):
                    continue
                frame = line[5:].strip()
                if frame == "[DONE]":
                    break
                event = json.loads(frame)
                kind = event.get("type")
                if kind == "response.output_text.delta":
                    summary.append(event.get("delta", ""))
                elif kind == "response.web_search_call.completed":
                    checked = True
                elif kind in ("response.failed", "response.incomplete", "error"):
                    return None
                elif kind == "response.completed":
                    response_body = event.get("response", {})
                    completed = response_body.get("status") == "completed"
                    for item in response_body.get("output", []):
                        checked |= (
                            item.get("type") == "web_search_call"
                            and item.get("status") == "completed"
                        )
                        for part in item.get("content", []):
                            for annotation in part.get("annotations", []):
                                if annotation.get("type") == "url_citation":
                                    annotations[annotation.get("url")] = annotation.get("title")
                elif kind == "response.output_text.annotation.added":
                    annotation = event.get("annotation", {})
                    if annotation.get("type") == "url_citation":
                        annotations[annotation.get("url")] = annotation.get("title")
    except (httpx.HTTPError, TimeoutError, ValueError, TypeError, AttributeError):
        return None
    valid = []
    for url, title in annotations.items():
        if not isinstance(url, str) or len(url) > 2048:
            continue
        try:
            parsed = urlsplit(url)
        except ValueError:
            continue
        if (
            parsed.scheme == "https"
            and parsed.hostname
            and not parsed.username
            and not parsed.password
        ):
            valid.append((url, str(title or parsed.hostname)[:200]))
    if not (completed and checked and valid and summary):
        return None
    return "".join(summary)[:5000], valid[:8]


def _pop_requested_rulesets(filters):
    requested = []
    if "ruleset_ids" in filters:
        requested.extend(filters.pop("ruleset_ids") or ())
    if "ruleset_id" in filters:
        if value := filters.pop("ruleset_id"):
            requested.append(value)
    return requested


def create_rule_tools(engine, client=None):
    async def same_rulesets(edition_id, revision, expected, requested):
        if not expected:
            return False
        if {v.casefold() for v in requested} == {v.casefold() for v in expected}:
            return True
        if engine is None:
            return False
        canonical_expected = await asyncio.to_thread(
            rules.resolve_rulesets, engine, edition_id, revision, expected
        )
        canonical_requested = await asyncio.to_thread(
            rules.resolve_rulesets, engine, edition_id, revision, requested
        )
        return (
            canonical_expected is not None
            and canonical_requested is not None
            and set(canonical_requested) == set(canonical_expected)
        )

    async def read(operation, args, *, filters=None, required=False):
        turn = run_rules.get()
        if not turn or turn.get("final") or turn.get("error"):
            return failed("rule_evidence_frozen")
        if required:
            turn["required"] = True
        options = turn["options"]
        edition_id = options.get("edition_id")
        if not edition_id:
            return failed("rule_edition_out_of_scope", edition_id=None)
        scope = turn.get("scope")
        filters = {k: v for k, v in (filters or {}).items() if v is not None}
        if scope is None:
            try:
                if "revision" not in turn:
                    turn["revision"] = await asyncio.to_thread(rules.pin_revision, engine)
                revision = turn["revision"]
            except rules.RuleSearchError as error:
                turn["last_failure"] = str(error)
                return failed(str(error), **error.context)
            preset = options.get("ruleset_id")
            if preset:
                requested = _pop_requested_rulesets(filters)
                if requested and not await same_rulesets(edition_id, revision, [preset], requested):
                    return failed("rule_scope_already_pinned")
            scope = {
                "publication_revision": revision,
                "edition_id": edition_id,
                **{
                    key: options[key]
                    for key in (
                        "answer_mode",
                        "ruleset_id",
                        "enabled_expansion_ids",
                    )
                    if key in options
                },
                **filters,
            }
        else:
            requested = _pop_requested_rulesets(filters)
            if requested:
                pinned = [
                    key
                    for key in dict.fromkeys(
                        group["ruleset_id"] for group in turn.get("groups", ())
                    )
                    if key != "unknown"
                ]
                if not await same_rulesets(
                    edition_id, scope["publication_revision"], pinned, requested
                ):
                    return failed("rule_scope_already_pinned")
            if any(
                scope.get(k, rules.RuleQuery.model_fields[k].get_default(call_default_factory=True))
                != v
                for k, v in filters.items()
            ):
                return failed("rule_scope_already_pinned")
        try:
            query = rules.RuleQuery.model_validate(scope)
            if turn.get("ruleset_unavailable"):
                return failed("ruleset_unavailable", **turn["ruleset_unavailable"])
            data = await asyncio.to_thread(operation, engine, query, *args)
            scope["publication_revision"] = data["revision"]
            turn["scope"] = scope
            turn["groups"] = data["groups"]
            turn.pop("last_failure", None)
            if required:
                _register(turn, data)
            return result("rule_evidence" if required else "rule_toc", data)
        except rules.RuleSearchError as error:
            turn["last_failure"] = str(error)
            if (
                str(error) == "rules_unavailable"
                and scope.get("answer_mode") == "smart_supplement"
                and not any(
                    scope.get(k)
                    for k in (
                        "ruleset_id",
                        "ruleset_ids",
                        "enabled_expansion_ids",
                        "query_expansion_ids",
                        "excluded_expansion_ids",
                    )
                )
                and await asyncio.to_thread(rules.revalidate_citations, engine, scope, [])
            ):
                # Only a currently published game with no local rules may use
                # a base-game web scope. Never invent a printing for a 422.
                turn["scope"] = scope
                turn["groups"] = [
                    {
                        "id": "unknown/base",
                        "ruleset_id": "unknown",
                        "expansion_ids": [],
                    }
                ]
            if str(error) == "ruleset_unavailable":
                turn["ruleset_unavailable"] = error.context
            return failed(str(error), **error.context)
        except ValidationError:
            return failed("invalid_rule_scope")

    @tool
    async def get_rule_toc(
        ruleset_id: str | None = None,
        query_expansion_ids: IDs | None = None,
        include_community: bool | None = None,
        intent: rules.Intent | None = None,
        excluded_expansion_ids: IDs | None = None,
    ) -> dict:
        """Read published sections for the bound game and scope before searching."""
        filters = {
            "ruleset_id": ruleset_id,
            "query_expansion_ids": query_expansion_ids,
            "include_community": include_community,
            "intent": intent,
            "excluded_expansion_ids": excluded_expansion_ids,
        }
        return await read(rules.read_toc, (), filters=filters)

    @tool
    async def search_game_rules(
        query: Annotated[str, Field(min_length=1, max_length=1000)],
        ruleset_ids: IDs | None = None,
        query_expansion_ids: IDs | None = None,
        include_community: bool | None = None,
        include_strategy: bool | None = None,
        intent: rules.Intent | None = None,
        excluded_expansion_ids: IDs | None = None,
    ) -> dict:
        """Search published rule evidence for the bound game.

        Set an intent from the user's actual request.
        """
        filters = {
            "ruleset_ids": ruleset_ids,
            "query_expansion_ids": query_expansion_ids,
            "include_community": include_community,
            "include_strategy": include_strategy,
            "intent": intent,
            "excluded_expansion_ids": excluded_expansion_ids,
        }
        return await read(rules.search, (query,), filters=filters, required=True)

    @tool
    async def read_rule_sections(section_ids: Sections) -> dict:
        """Read the exact section IDs for the bound game in the already pinned rule scope."""
        return await read(rules.read_sections, (section_ids,), required=True)

    @tool
    async def web_search_rules(game_title: str, query: str) -> dict:
        """Verify sparse or conflicting evidence, or check a requested recent ruling online."""
        turn = run_rules.get()
        if not turn or turn["options"].get("answer_mode") != "smart_supplement":
            return failed("web_search_unavailable")
        if turn.get("final") or turn.get("error"):
            return failed("rule_evidence_frozen")
        turn["required"] = True
        scope = turn.get("scope")
        if scope is None or len(turn.get("groups", [])) != 1 or turn.get("web_attempted"):
            return failed("web_search_scope_unavailable")
        turn["web_attempted"] = True
        group = turn["groups"][0]
        # Send the user's question and the server-scoped identifiers. The model's
        # rewritten query can include licensed library text.
        scoped_game = (
            f"{scope['edition_id']} / {group['ruleset_id']} "
            f"/ {', '.join(group['expansion_ids']) or 'base game'}"
        )
        output = await fetch_web_evidence(
            client,
            ProviderSettings.from_env(),
            scoped_game,
            turn["question"],
        )
        if output is None:
            return failed("web_search_unverified")
        turn.pop("last_failure", None)
        summary, urls = output
        data = {
            "revision": scope["publication_revision"],
            "official_matches": [],
            "community_matches": [],
            "related_notes": [],
            "matched_glossary": [],
            "potential_conflicts": [],
            "web_matches": [
                {
                    "evidenceId": "W01",
                    "evidenceIds": [f"W{i:02}" for i in range(1, len(urls) + 1)],
                    "content": summary,
                    "editionScope": "unknown",
                    "group": group["id"],
                }
            ],
            "citations": [
                {
                    "evidenceId": f"W{i:02}",
                    "sourceType": "web_search",
                    "url": url,
                    "title": title,
                    "sourceAuthority": "community",
                    "editionScope": "unknown",
                    "group": group["id"],
                    "publicationRevision": scope["publication_revision"],
                }
                for i, (url, title) in enumerate(urls, 1)
            ],
        }
        _register(turn, data)
        return result("rule_evidence", data)

    @tool
    async def finalize_rule_evidence(
        answer_status: FINAL_STATES,
        used_evidence_ids: Annotated[list[str], Field(max_length=40)],
        runtime: ToolRuntime,
    ) -> dict:
        """Confirm the exact applicable evidence IDs before giving the final rule answer."""
        turn = run_rules.get()
        if turn and not (turn.get("final") or turn.get("error")) and used_evidence_ids:
            saved = turn.get("candidates", {})
            candidates = [saved[key] for key in used_evidence_ids if key in saved]
            if candidates and not await asyncio.to_thread(
                rules.revalidate_citations,
                engine,
                turn["scope"],
                candidates,
            ):
                consume_repair(turn)
                return failed(turn.get("error", "rule_evidence_withdrawn"))
        receipt = finalize(turn, answer_status, used_evidence_ids)
        if turn and receipt["status"] == "succeeded":
            turn.setdefault("finalize_call_id", runtime.tool_call_id)
        return receipt

    return (
        get_rule_toc,
        search_game_rules,
        read_rule_sections,
        web_search_rules,
        finalize_rule_evidence,
    )
