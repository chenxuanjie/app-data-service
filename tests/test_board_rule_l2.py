"""Opt-in L2 acceptance for a local v3.9 corpus using the isolated test database."""

import json
import os
from copy import deepcopy
from pathlib import Path
from statistics import mean

import pytest
import yaml

from app_data_service.modules.board_game_agent import catalog_models as m
from app_data_service.modules.board_game_agent import rule_search
from app_data_service.modules.board_game_agent.catalog_import import plan_library
from app_data_service.modules.board_game_agent.catalog_service import (
    detail,
    edition_row,
    import_library,
    public_snapshot,
    publish_library,
)


def _test_publication(archive):
    """Expose approved test locators in an isolated database for recall measurement."""
    plan = deepcopy(archive)
    snapshot = {row["snapshot"]["id"]: row["snapshot"] for row in plan.sources}
    resources = {row["id"]: row for row in plan.rows[m.resources.name]}
    for row in plan.rows[m.rule_chunks.name] + plan.rows[m.rule_notes.name]:
        if row["visibility"] == "public" and row["ai_enabled"]:
            continue
        game_id = row["edition_id"]
        sources = {source["id"]: source for source in snapshot[game_id]["sources"]}
        refs = []
        for ref in row["evidence_refs"]:
            source = sources[ref["source_id"]]
            resource_id = f"{game_id}:source:{source['id']}"
            resources[resource_id].update(visibility="public", ai_enabled=True)
            refs.append(
                {key: value for key, value in ref.items() if key not in {"quote", "post_id"}}
                | {
                    "source_type": source["kind"],
                    "resource_id": resource_id,
                }
            )
        row.update(visibility="public", ai_enabled=True, evidence_refs=refs)
    return plan


def _run_case(db, edition, revision, case):
    context = dict(case.get("context", {}))
    context.pop("player_count", None)
    context.update(
        rule_search.question_filters(
            db.runtime,
            edition,
            revision,
            case["query"],
            context.get("enabled_expansion_ids", []),
            context,
        )
    )
    options = rule_search.RuleQuery(
        edition_id=edition,
        answer_mode=case.get("mode", "official_only"),
        publication_revision=revision,
        **context,
    )
    expected = case.get("expect_status", 200)
    try:
        result = rule_search.search(db.runtime, options, case["query"])
    except rule_search.RuleSearchError as error:
        assert (error.status, str(error)) == (expected, case.get("expect_error")), case["id"]
        return None
    assert expected == 200, case["id"]
    matches = result["official_matches"] + result["community_matches"]
    needed = set(case.get("required_chunks", ()))
    pages = set(case.get("required_pages", ()))
    ids = {row["chunkId"] for row in matches}
    actual_pages = {
        page
        for row in result["citations"]
        if row.get("page")
        for page in range(row["page"], (row.get("pageEnd") or row["page"]) + 1)
    }
    top = set(dict.fromkeys(row["chunkId"] for row in result["ranked_matches"][:5]))
    forbidden = set(case.get("forbidden_chunk_ids", ()))
    assert not ids & forbidden, (case["id"], ids & forbidden)
    disallowed = set(case.get("forbidden_authorities", ()))
    if options.answer_mode == "official_only":
        disallowed.update(("community", "designer_ruling"))
    assert not {row["sourceAuthority"] for row in matches} & disallowed, case["id"]
    assert not (
        {row.get("rulesetId") for row in result["citations"]}
        & set(case.get("forbidden_rulesets", ()))
    ), case["id"]
    assert not result["web_matches"], case["id"]
    assert all("quote" not in row for row in result["citations"]), case["id"]
    return {
        "id": case["id"],
        "blind": case.get("blind", False),
        "needed": len(needed),
        "hits": len(needed & top),
        "complete": needed <= ids and pages <= actual_pages,
        "scored": bool(needed or pages),
        "missing": sorted(needed - ids),
        "missing_pages": sorted(pages - actual_pages),
        "ranked": sorted(top),
    }


def _summary(rows):
    positive = [row for row in rows if row["needed"]]
    scored = [row for row in rows if row["scored"]]
    return {
        "recall_at_5": mean(row["hits"] / row["needed"] for row in positive) if positive else None,
        "total_hits": sum(row["hits"] for row in positive),
        "total_required": sum(row["needed"] for row in positive),
        "complete": sum(row["complete"] for row in scored),
        "scored": len(scored),
    }


def test_local_corpus_l2(request, tmp_path):
    directory = os.environ.get("BOARD_L2_LIBRARY")
    if not directory:
        pytest.skip("Set BOARD_L2_LIBRARY to your local v3.9 source corpus for L2.")
    db = request.getfixturevalue("db")
    root = Path(directory)
    game_filter = os.environ.get("BOARD_L2_GAME")
    plan = plan_library(root, [game_filter] if game_filter else None)
    assert not plan.errors, plan.errors
    store = tmp_path / "objects"
    store.mkdir()
    archive = import_library(db.migrator, plan, store)
    published = publish_library(db.migrator, archive["batch_id"], store)
    with public_snapshot(db.runtime) as (connection, revision):
        for expected in plan.rows[m.editions.name]:
            row = edition_row(connection, revision, expected["id"])
            result = detail(connection, revision, row, "zhHans")["edition"]
            for key, value in m.play_details(expected).items():
                assert result[key] == value
    public_editions = {
        row["edition_id"]
        for row in plan.rows[m.rule_chunks.name]
        if row["visibility"] == "public" and row["ai_enabled"]
    }
    archive_editions = {row["id"] for row in plan.rows[m.editions.name]} - public_editions
    with db.runtime.begin() as connection:
        connection.exec_driver_sql("SELECT set_config('app.app_id','board_game_agent',true)")
        if archive_editions:
            assert not connection.scalar(
                m.rule_chunks.select()
                .where(m.rule_chunks.c.edition_id.in_(archive_editions))
                .limit(1)
            )
            assert not connection.scalar(
                m.rule_notes.select()
                .where(m.rule_notes.c.edition_id.in_(archive_editions))
                .limit(1)
            )
        assert not connection.scalar(
            m.resources.select().where(m.resources.c.visibility != "public").limit(1)
        )
    for edition_id in sorted(archive_editions):
        options = rule_search.RuleQuery(
            edition_id=edition_id, publication_revision=published["revision"]
        )
        with pytest.raises(rule_search.RuleSearchError, match="rules_unavailable"):
            rule_search.read_toc(db.runtime, options)

    if archive_editions:
        draft = import_library(db.migrator, _test_publication(plan), store)
        selected = publish_library(db.migrator, draft["batch_id"], store)["revision"]
    else:
        selected = published["revision"]
    report = {}
    for game in plan.rows[m.editions.name]:
        edition = game["id"]
        path = root / "games" / edition / "rules/eval.yaml"
        cases = yaml.safe_load(path.read_text(encoding="utf-8"))["cases"]
        rows = [row for case in cases if (row := _run_case(db, edition, selected, case))]
        report[edition] = {
            **_summary(rows),
            "questions": len(cases),
            "negative": len(cases) - len(rows),
            "blind": _summary([row for row in rows if row["blind"]]),
            "misses": [row for row in rows if not row["complete"]],
        }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    for edition, scores in report.items():
        assert scores["recall_at_5"] >= 0.90, (edition, scores)
        assert scores["complete"] / scores["scored"] >= 0.85, (edition, scores)
