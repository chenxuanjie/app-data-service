"""One scoped PostgreSQL query path for anonymous readers and the board agent."""

import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Literal
from urllib.parse import quote

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field

from . import catalog_models as m
from .catalog_service import edition_row, public_snapshot
from .generated_faq import FAQ_PATH

AnswerMode = Literal["official_only", "library_all", "smart_supplement"]
Intent = Literal["ruling", "exclude", "inquiry", "compare"]
MAX_SECTIONS = 100
AUTHORITY = {"official": 1.0, "designer_ruling": 0.9, "community": 0.7}


class RuleQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    edition_id: str = Field(min_length=1, max_length=80)
    answer_mode: AnswerMode = "official_only"
    publication_revision: int | None = Field(default=None, ge=0)
    ruleset_id: str | None = Field(default=None, min_length=1, max_length=120)
    ruleset_ids: list[str] = Field(default_factory=list, max_length=5)
    enabled_expansion_ids: list[str] = Field(default_factory=list, max_length=16)
    query_expansion_ids: list[str] = Field(default_factory=list, max_length=16)
    excluded_expansion_ids: list[str] = Field(default_factory=list, max_length=16)
    intent: Intent = "ruling"
    include_community: bool = True
    include_strategy: bool = False


class RuleSearchError(ValueError):
    def __init__(self, code, status=422, **context):
        super().__init__(code)
        self.status = status
        self.context = context


@dataclass(frozen=True)
class Group:
    name: str
    ruleset_id: str
    label: str
    expansion_ids: tuple[str, ...]
    verified_only: bool
    ruleset_aliases: tuple[str, ...]


def _rows(connection, table, edition):
    return connection.execute(
        sa.select(table).where(
            table.c.batch_id == edition["batch_id"],
            table.c.edition_id == edition["id"],
        )
    ).mappings()


def _match_rulesets(saved, requested):
    selected = {}
    for label in requested:
        matches = [
            row
            for key, row in saved.items()
            if label.casefold() in {value.casefold() for value in (key, *row["aliases"])}
        ]
        if len(matches) != 1:
            raise RuleSearchError("ruleset_unavailable", ruleset_id=label)
        selected[matches[0]["ruleset_id"]] = matches[0]
    return list(selected.values())


def _rulesets(connection, edition, options):
    saved = {row["ruleset_id"]: row for row in _rows(connection, m.rulesets, edition)}
    requested = options.ruleset_ids or ([options.ruleset_id] if options.ruleset_id else [])
    if not saved:
        raise RuleSearchError("rules_unavailable", 404)
    if not requested:
        return [next(row for row in saved.values() if row["is_default"])]
    if len(requested) > 1 and options.intent != "compare":
        raise RuleSearchError("ruleset_comparison_required")
    return _match_rulesets(saved, requested)


def _effective(expansions, selected, excluded, ruleset):
    active = set(selected)
    while pending := (active - expansions.keys()) or {
        dep for key in active for dep in expansions[key]["requires"] if dep not in active
    }:
        if pending - expansions.keys():
            raise RuleSearchError("expansion_unavailable", expansion_ids=sorted(pending))
        active.update(pending)
    if active.intersection(excluded):
        raise RuleSearchError(
            "expansion_dependency_required", expansion_ids=sorted(active & excluded)
        )
    issues = []
    for key in sorted(active):
        row = expansions[key]
        compatible = row["compatible_rulesets"]
        if compatible and "all" not in compatible and ruleset not in compatible:
            raise RuleSearchError("expansion_ruleset_unavailable", expansion_id=key)
        for other in sorted(active.intersection(row["incompatible_with"])):
            if other <= key:
                continue
            refs = row["incompatibility_refs"].get(other, [])
            if any(ref["scope"] in ("all", ruleset) for ref in refs):
                raise RuleSearchError(
                    "incompatible_expansions",
                    expansion_ids=[key, other],
                    citations=[ref["evidence"] for ref in refs if ref.get("evidence")],
                )
            issues.append(
                {"code": "expansion_compatibility_unknown", "expansion_ids": [key, other]}
            )
        if row["status"] != "complete":
            issues.append(
                {
                    "code": "expansion_coverage_gap",
                    "expansion_id": key,
                    "status": row["status"],
                }
            )
    return tuple(sorted(active)), issues


def _scope(connection, revision, current, options):
    edition = edition_row(connection, revision, options.edition_id)
    if edition is None or edition_row(connection, current, options.edition_id) is None:
        raise RuleSearchError("rules_unavailable", 404)
    rulesets = _rulesets(connection, edition, options)
    expansions = {row["expansion_id"]: row for row in _rows(connection, m.expansions, edition)}
    enabled = set(options.enabled_expansion_ids)
    temporary = set(options.query_expansion_ids)
    excluded = set(options.excluded_expansion_ids)
    if options.ruleset_id and options.ruleset_ids:
        raise RuleSearchError("ambiguous_ruleset")
    if (temporary and options.intent not in ("compare", "inquiry")) or (
        excluded and options.intent != "exclude"
    ):
        raise RuleSearchError("invalid_expansion_intent")
    if (options.intent == "inquiry" and not temporary) or (
        options.intent == "exclude" and not excluded
    ):
        raise RuleSearchError(
            "expansion_intent_requires_selection",
            available_expansion_ids=sorted(expansions.keys()),
        )
    if unknown := (enabled | temporary | excluded) - expansions.keys():
        raise RuleSearchError(
            "expansion_unavailable",
            expansion_ids=sorted(unknown),
            available_expansion_ids=sorted(expansions.keys()),
        )
    if options.intent == "compare":
        selections = [("base", set()), *((key, {key}) for key in sorted(temporary))]
    elif options.intent == "inquiry":
        selections = [("inquiry", temporary)]
    else:
        selections = [("ruling", enabled - excluded)]
    if len(rulesets) * len(selections) > 20:
        raise RuleSearchError("rule_scope_budget")
    groups, issues = [], []
    for ruleset in rulesets:
        for name, selected in selections:
            key = ruleset["ruleset_id"]
            effective, found = _effective(expansions, selected, excluded, key)
            group_name = f"{key}/{name}"
            groups.append(
                Group(
                    group_name,
                    key,
                    ruleset["label"],
                    effective,
                    len(rulesets) > 1,
                    tuple(ruleset["aliases"]),
                )
            )
            issues.extend({**issue, "group": group_name} for issue in found)
    return edition, expansions, groups, issues


def _filter(table, edition, group):
    scope = [group.ruleset_id] if group.verified_only else [group.ruleset_id, "unknown"]
    return (
        table.c.batch_id == edition["batch_id"],
        table.c.edition_id == edition["id"],
        table.c.ruleset_ids.overlap(scope),
        table.c.requires_expansion_ids.contained_by(list(group.expansion_ids)),
        sa.or_(table.c.expansion_id.is_(None), table.c.expansion_id.in_(group.expansion_ids)),
        table.c.visibility == "public",
        table.c.enabled,
        table.c.ai_enabled,
    )


def _chunks(edition, group, options):
    table = m.rule_chunks
    statement = sa.select(table).where(*_filter(table, edition, group))
    if options.answer_mode == "official_only" or not options.include_community:
        statement = statement.where(table.c.source_authority == "official")
    if options.answer_mode == "official_only" or not options.include_strategy:
        statement = statement.where(table.c.content_type != "strategy")
    return statement


def _glossary(connection, edition, group, query):
    matched = []
    query = query.casefold()
    for row in _rows(connection, m.rule_glossary, edition):
        if row["expansion_id"] and row["expansion_id"] not in group.expansion_ids:
            continue
        variants = [row["zh_term"], row["en_term"], *row["aliases"]]
        if any(
            re.search(r"(?<![a-z0-9])" + re.escape(v.casefold()) + r"(?![a-z0-9])", query)
            if v.isascii()
            else v.casefold() in query
            for v in variants
            if v
        ):
            matched.append(row)
    return matched


def _lexical(statement, query, glossary, group, limit):
    # A printing alias already resolved by the scope should not rank editorial
    # passages merely because they repeat the printing's name or year.
    query_text = query
    for alias in sorted(group.ruleset_aliases, key=len, reverse=True):
        if len(alias) >= 4:
            query_text = re.sub(
                r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9])",
                "",
                query_text,
                flags=re.IGNORECASE,
            )
    query = query_text.strip() or query
    table = m.rule_chunks
    words = re.findall(r"[a-z0-9]+", query.casefold())
    chinese = re.findall(r"[\u3400-\u9fff]+", query)
    phrases = [
        term[offset : offset + width]
        for term in sorted(chinese, key=len, reverse=True)
        for width in (3, 2)
        for offset in range(max(0, len(term) - width + 1))
    ]
    aliases = [
        term for row in glossary for term in (row["en_term"], row["zh_term"], *row["aliases"])
    ]
    tokens = list(
        dict.fromkeys(
            words
            + [term for alias in aliases for term in re.findall(r"[a-z0-9]+", alias.casefold())]
        )
    )[:40]
    ts = sa.func.websearch_to_tsquery(
        sa.literal_column("'english'::regconfig"), " OR ".join(tokens)
    )
    target_ids = [row["target_section_id"] for row in glossary if row["target_section_id"]]
    exact_terms = list(dict.fromkeys(aliases + chinese + phrases))[:48]
    content = sa.func.lower(table.c.content)
    title = sa.func.lower(table.c.title)
    tags = sa.func.lower(sa.func.array_to_string(table.c.search_tags, " "))
    tests = [
        sa.or_(
            content.contains(term.casefold(), autoescape=True),
            title.contains(term.casefold(), autoescape=True),
            tags.contains(term.casefold(), autoescape=True),
        )
        for term in exact_terms
    ]
    title_score = sum(
        sa.case((title.contains(term.casefold(), autoescape=True), 0.3), else_=0.0)
        for term in exact_terms
    )
    weak = list(
        dict.fromkeys(
            char
            for phrase in chinese
            for char in phrase
            if char not in "的一了之后和有请怎么吗牌时这能"
        )
    )[:28]
    heading_matches = [
        sa.or_(title.contains(char, autoescape=True), tags.contains(char, autoescape=True))
        for char in weak
    ]
    weak_score = sum(sa.case((test, 0.11), else_=0.0) for test in heading_matches)
    target = table.c.chunk_id.in_(target_ids)
    rank = (
        sa.func.ts_rank_cd(table.c.tsv_en, ts)
        + sa.func.similarity(query, table.c.content)
        + sum(sa.case((test, 0.16), else_=0.0) for test in tests)
        + title_score
        + weak_score
        + sa.case((target, 0.75), else_=0.0)
    ) * sa.case(AUTHORITY, value=table.c.source_authority, else_=0.0)
    return (
        statement.where(
            sa.or_(table.c.tsv_en.op("@@")(ts), table.c.content.op("%")(query), target, *tests)
        )
        .order_by(rank.desc(), table.c.chunk_id)
        .limit(limit)
    )


def _pages(row):
    return {
        (ref.get("resource_id") or ref.get("source_id"), ref.get("page_start"))
        for ref in row["evidence_refs"]
        if ref["kind"] == "pdf"
    }


def _context_matches(connection, statement, selected, limit):
    """Resolve exact section names and companion rules tied to the same page."""
    anchors = selected[:2]
    if not anchors:
        return selected, []
    explicit, related = [], []
    # An unscoped FAQ can identify a card, but only the scoped rule can
    # establish its effect for this printing. Keep both as separate hits.
    questions = [
        row["content"].partition("**答**")[0].casefold()
        for row in selected[:5]
        if row["content_type"] == "faq"
        and row["source_authority"] == "official"
        and row["ruleset_ids"] == ["unknown"]
    ]
    companions = []
    already = {row["chunk_id"] for row in anchors}
    for candidate in connection.execute(
        statement.where(
            m.rule_chunks.c.chunk_id.not_in(already),
            m.rule_chunks.c.source_authority == "official",
        )
        .order_by(m.rule_chunks.c.chunk_id)
        .limit(500)
    ).mappings():
        name = re.split(r"[（(]", candidate["title"], maxsplit=1)[0].strip().casefold()
        tags = [tag.casefold() for tag in candidate["search_tags"] if len(tag) >= 4]
        if (
            questions
            and candidate["content_type"] not in ("faq", "ruling")
            and candidate["ruleset_ids"] != ["unknown"]
            and not candidate["expansion_id"]
            and len(name) >= 3
            and any(name in q for q in questions)
        ):
            companions.append(candidate)
        for rank, anchor in enumerate(anchors):
            if not set(anchor["ruleset_ids"]).intersection(candidate["ruleset_ids"]):
                continue
            content = anchor["content"].casefold()
            if len(name) >= 3 and name in content:
                explicit.append((rank, candidate))
                break
            if _pages(anchor) & _pages(candidate) and any(tag in content for tag in tags):
                related.append(candidate)
                break
    best = [row for _, row in sorted(explicit, key=lambda pair: pair[0])[:2]]
    by_id = {row["chunk_id"]: row for row in (*anchors, *companions[:1], *best, *selected)}
    return list(by_id.values())[:limit], related[:8]


def _closure(connection, statement, selected):
    table = m.rule_chunks
    rows = {row["chunk_id"]: row for row in selected}
    # A bounded closure adds both the applicable overrides and their targets.
    while rows and len(rows) < MAX_SECTIONS:
        ids = list(rows)
        targets = {key for row in rows.values() for key in row["overrides_chunk_ids"]} - rows.keys()
        added = list(
            connection.execute(
                statement.where(
                    table.c.chunk_id.not_in(ids),
                    sa.or_(table.c.chunk_id.in_(targets), table.c.overrides_chunk_ids.overlap(ids)),
                    table.c.source_authority == "official",
                )
                .order_by(table.c.chunk_id)
                .limit(MAX_SECTIONS - len(rows))
            ).mappings()
        )
        if not added:
            break
        rows.update((row["chunk_id"], row) for row in added)
    return list(rows.values())


def _potential_conflicts(rows):
    by_target = defaultdict(set)
    superseded = set()
    for row in rows:
        superseded.update(row["overrides_chunk_ids"])
        for target in row["overrides_chunk_ids"]:
            by_target[target].add(row["chunk_id"])
    return [
        {"targetChunkId": target, "candidateChunkIds": sorted(active)}
        for target, ids in sorted(by_target.items())
        if len(active := ids - superseded) > 1
    ]


def _reader_faq(row):
    return (
        row["id"] == f"{row['edition_id']}:derived:faq"
        and row["path"] == FAQ_PATH
        and row["document_type"] == "faq"
        and row["origin"] == "compiled"
        and row["expansion_id"] is None
        and row["visibility"] == "public"
        and row["enabled"]
        and row["status"] == "available"
    )


def _faq_index(connection, edition, available):
    """Resolve actual reader membership at the pinned revision, never by chunk name."""
    key = f"{edition['id']}:derived:faq"
    if key not in available or not _reader_faq(available[key]):
        return {}
    files = m.file_bodies
    resources = m.resources
    pinned = (
        connection.execute(
            sa.select(resources, files.c.json_body["items"].label("items"))
            .join(files, files.c.sha256 == resources.c.file_sha256)
            .where(
                resources.c.batch_id == edition["batch_id"],
                resources.c.edition_id == edition["id"],
                resources.c.id == key,
            )
        )
        .mappings()
        .one_or_none()
    )
    # A legacy or file-only publication has no verifiable SQL item index.
    if not pinned or not _reader_faq(pinned) or not pinned["items"]:
        return {}
    current = available[key]
    allowed = None
    for batch in {current["batch_id"], edition["batch_id"]}:
        table = m.rule_chunks
        ids = set(
            connection.scalars(
                sa.select(table.c.chunk_id).where(
                    table.c.batch_id == batch,
                    table.c.edition_id == edition["id"],
                    table.c.ai_enabled,
                    table.c.enabled,
                    table.c.visibility == "public",
                    table.c.content_type.in_(("faq", "ruling")),
                )
            )
        )
        allowed = ids if allowed is None else allowed & ids
    if current["file_sha256"] != pinned["file_sha256"]:
        head = connection.scalar(
            sa.select(files.c.json_body).where(files.c.sha256 == current["file_sha256"])
        )
        current_items = {x["id"]: x for x in (head or {}).get("items", [])}
        allowed &= {
            x["id"]
            for x in pinned["items"]
            if x["id"] in current_items
            and all(
                x.get(field) == current_items[x["id"]].get(field)
                for field in ("authority", "ruleset_ids", "content_processing", "disputed")
            )
        }
    return {
        x["id"]: {
            "resourceId": key,
            "fileSha256": pinned["file_sha256"],
            "authority": x["authority"],
            "rulesets": x["ruleset_ids"],
            "origin": x["content_origin"],
            "sources": {s["permalink"]: (s["source_id"], s["authority"]) for s in x["sources"]},
        }
        for x in pinned["items"]
        if x["id"] in allowed
        and x.get("content_processing") == "faithful"
        and x.get("disputed") is False
    }


def _references(connection, current, edition, refs):
    ids = {ref.get("resource_id") for ref in refs} - {None}
    if not ids:
        return {}
    head_row = edition_row(connection, current, edition["id"])
    return {
        row["id"]: row
        for row in _rows(connection, m.resources, head_row)
        if row["id"] in ids and (row["ai_enabled"] or _reader_faq(row))
    }


def _applicable_refs(row, group, current_resources):
    return [
        ref
        for ref in row["evidence_refs"]
        if ref.get("ruleset_id") in (None, group.ruleset_id)
        and (not ref.get("resource_id") or ref["resource_id"] in current_resources)
        and (ref["kind"] != "pdf" or ref.get("resource_id") or ref.get("source_id"))
    ]


def _attach_faq(citation, row, ref, faq_items):
    item = faq_items.get(row["chunk_id"])
    if (
        not item
        or row["content_type"] not in ("faq", "ruling")
        or row["source_authority"] != item["authority"]
        or row["ruleset_ids"] != item["rulesets"]
        or row["expansion_id"]
        or row["requires_expansion_ids"]
    ):
        return
    link = ref.get("permalink")
    if link:
        # The public summary can name the source even when its archive is private.
        source = item["sources"].get(link)
        if (
            not source
            or ref["authority"] != source[1]
            or ref.get("source_id") not in (None, source[0])
        ):
            return
        citation["sourceId"] = source[0]
    elif item["sources"]:
        return
    else:
        for field in ("url", "rects", "anchorText", "page", "pageEnd"):
            citation.pop(field, None)
    citation.update(
        sourceType="faq",
        documentType="faq",
        faqItemId=row["chunk_id"],
        resourceId=item["resourceId"],
        fileSha256=item["fileSha256"],
    )


def _cite(result, row, group, expansions, current_resources, faq_items=None):
    output = []
    for ref in _applicable_refs(row, group, current_resources):
        source = ref.get("resource_id")
        expansion = expansions.get(row["expansion_id"])
        scope = "unknown" if row["ruleset_ids"] == ["unknown"] else "verified"
        citation = {
            "sourceType": ref.get("source_type", "rulebook"),
            "title": ref.get("title") or row.get("title") or row.get("summary"),
            "sourceAuthority": ref["authority"],
            "contentOrigin": row.get("content_origin"),
            "editionScope": scope,
            "edition": group.label if scope == "verified" else None,
            "rulesetId": ref.get("ruleset_id")
            or (group.ruleset_id if scope == "verified" else None),
            "expansionId": row["expansion_id"],
            "expansionLabel": expansion["titles"]["zhHans"] if expansion else None,
            "language": row.get("language"),
            "sourceLanguage": row.get("source_language"),
            "section": row.get("section_path"),
            "group": group.name,
            "publicationRevision": result["revision"],
        }
        for column, wire in (
            ("page_start", "page"),
            ("page_end", "pageEnd"),
            ("author", "author"),
            ("author_role", "authorRole"),
            ("posted_at", "postedAt"),
            ("retrieved_at", "retrievedAt"),
            ("updated_at", "updatedAt"),
            ("permalink", "url"),
        ):
            if column in ref:
                citation[wire] = ref[column]
        if ref.get("permalink"):
            citation["permalink"] = ref["permalink"]
        if ref.get("source_id"):
            citation["sourceId"] = ref["source_id"]
        if source:
            digest = ref["file_sha256"]
            revision = result["revision"]
            citation.update(
                sourceId=ref["source_id"],
                resourceId=source,
                fileSha256=digest,
                url=ref.get("permalink")
                or (
                    f"/v1/apps/board_game_agent/catalog/resources/{quote(source, safe='')}/content"
                    f"?version={digest}&publication_revision={revision}"
                ),
            )
            if ref.get("kind") == "pdf":
                if isinstance(ref.get("rects"), list) and ref["rects"]:
                    citation["rects"] = [
                        {k: rect[k] for k in ("page", "x0", "y0", "x1", "y1")}
                        for rect in ref["rects"]
                    ]
                if isinstance(ref.get("anchor_text"), str) and ref["anchor_text"]:
                    citation["anchorText"] = ref["anchor_text"]
        if faq_items:
            _attach_faq(citation, row, ref, faq_items)
        by_value = next(
            (
                old
                for old in result["citations"]
                if (old.keys() - {"evidenceId"}) == citation.keys()
                and all(old[k] == v for k, v in citation.items())
            ),
            None,
        )
        if by_value is None:
            by_value = {"evidenceId": f"E{len(result['citations']) + 1:02}", **citation}
            result["citations"].append(by_value)
        output.append(by_value["evidenceId"])
    return output


def _notes(connection, edition, group, options, visible_ids):
    table = m.rule_notes
    statement = (
        sa.select(table)
        .where(*_filter(table, edition, group), table.c.chunk_ids.overlap(visible_ids))
        .order_by(table.c.note_id)
        .limit(MAX_SECTIONS)
    )
    for row in connection.execute(statement).mappings():
        if set(row["chunk_ids"]) - set(visible_ids):
            continue
        if (options.answer_mode == "official_only" or not options.include_community) and any(
            ref["authority"] != "official" for ref in row["evidence_refs"]
        ):
            continue
        yield row


def _read(engine, options, *, query=None, section_ids=None, limit=5, toc=False):
    with public_snapshot(engine) as (connection, current):
        if current is None:
            raise RuleSearchError("rules_unavailable", 404)
        revision = current if options.publication_revision is None else options.publication_revision
        edition, expansions, groups, issues = _scope(connection, revision, current, options)
        result = {
            "revision": revision,
            "edition_id": options.edition_id,
            "answer_mode": options.answer_mode,
            "groups": [
                {
                    "id": group.name,
                    "ruleset_id": group.ruleset_id,
                    "expansion_ids": group.expansion_ids,
                }
                for group in groups
            ],
            "scope_issues": issues,
            "official_matches": [],
            "community_matches": [],
            "web_matches": [],
            "related_notes": [],
            "matched_glossary": [],
            "citations": [],
            "sections": [],
            "potential_conflicts": [],
            "ranked_matches": [],
        }
        faq_items = None
        for group in groups:
            base = _chunks(edition, group, options)
            if revision != current:
                # A pinned answer may use the old wording only while the
                # current publication still permits this evidence in this mode.
                head = edition_row(connection, current, edition["id"])
                live = m.rule_chunks.alias("live")
                permitted = sa.select(live.c.chunk_id).where(*_filter(live, head, group))
                if options.answer_mode == "official_only" or not options.include_community:
                    permitted = permitted.where(live.c.source_authority == "official")
                base = base.where(
                    sa.or_(
                        m.rule_chunks.c.content_type.not_in(("faq", "ruling")),
                        m.rule_chunks.c.chunk_id.in_(permitted),
                    )
                )
            eligible_ids = set(connection.scalars(base.with_only_columns(m.rule_chunks.c.chunk_id)))
            if toc:
                selected = list(
                    connection.execute(
                        base.order_by(m.rule_chunks.c.section_path, m.rule_chunks.c.chunk_id).limit(
                            1000
                        )
                    ).mappings()
                )
                current_resources = _references(
                    connection,
                    current,
                    edition,
                    [ref for row in selected for ref in row["evidence_refs"]],
                )
                result["sections"].extend(
                    {
                        **{
                            key: row[key]
                            for key in (
                                "chunk_id",
                                "title",
                                "section_path",
                                "ruleset_ids",
                                "expansion_id",
                            )
                        },
                        "group": group.name,
                    }
                    for row in selected
                    if _applicable_refs(row, group, current_resources)
                )
                continue
            if section_ids is None:
                glossary = [
                    row
                    for row in _glossary(connection, edition, group, query)
                    if not row["target_section_id"] or row["target_section_id"] in eligible_ids
                ]
                result["matched_glossary"].extend(
                    {"en": row["en_term"], "zh": row["zh_term"], "group": group.name}
                    for row in glossary
                )
                statement = _lexical(base, query, glossary, group, limit)
            else:
                statement = base.where(m.rule_chunks.c.chunk_id.in_(section_ids)).order_by(
                    m.rule_chunks.c.chunk_id
                )
            selected = list(connection.execute(statement).mappings())
            related = []
            if query is not None:
                selected, related = _context_matches(connection, base, selected, limit)
            rows = _closure(connection, base, [*selected, *related])
            notes = list(
                _notes(connection, edition, group, options, [row["chunk_id"] for row in rows])
            )
            refs = [ref for row in (*rows, *notes) for ref in row["evidence_refs"]]
            need_faq = faq_items is None and any(
                row["content_type"] in ("faq", "ruling") for row in rows
            )
            if need_faq:
                refs.append({"resource_id": f"{edition['id']}:derived:faq"})
            current_resources = _references(connection, current, edition, refs)
            if need_faq:
                faq_items = _faq_index(connection, edition, current_resources)
            visible = set()
            for row in rows:
                ids = _cite(result, row, group, expansions, current_resources, faq_items)
                if not ids:
                    continue
                visible.add(row["chunk_id"])
                field = (
                    "official_matches"
                    if row["source_authority"] == "official"
                    else "community_matches"
                )
                result[field].append(
                    {
                        "evidenceId": ids[0],
                        "evidenceIds": ids,
                        "chunkId": row["chunk_id"],
                        "title": row["title"],
                        "content": row["content"],
                        "section": row["section_path"],
                        "editionScope": "unknown"
                        if row["ruleset_ids"] == ["unknown"]
                        else "verified",
                        "group": group.name,
                        "sourceAuthority": row["source_authority"],
                        "usage": "version_context" if len(row["ruleset_ids"]) > 1 else "rule",
                        "requiresExpansionIds": row["requires_expansion_ids"],
                        "overridesChunkIds": [
                            key for key in row["overrides_chunk_ids"] if key in eligible_ids
                        ],
                    }
                )
            result["ranked_matches"].extend(
                {"chunkId": row["chunk_id"], "group": group.name}
                for row in selected
                if row["chunk_id"] in visible
            )
            visible_rows = [row for row in rows if row["chunk_id"] in visible]
            superseded = {target for row in visible_rows for target in row["overrides_chunk_ids"]}
            for row in notes:
                if set(row["chunk_ids"]) - visible:
                    continue
                if row["kind"] == "diff" and len(row["ruleset_ids"]) > 1:
                    result["scope_issues"].append(
                        {
                            "code": "version_sensitive",
                            "group": group.name,
                            "chunk_ids": row["chunk_ids"],
                        }
                    )
                    continue
                ids = _cite(result, row, group, expansions, current_resources)
                if len(ids) >= (2 if row["kind"] in ("diff", "conflict") else 1):
                    note_payload = {
                        "noteId": row["note_id"],
                        "kind": row["kind"],
                        "summary": row["summary"],
                        "detail": row["detail"],
                        "evidenceIds": ids,
                        "chunkIds": list(row["chunk_ids"]),
                        "group": group.name,
                    }
                    if row["kind"] == "conflict":
                        note_payload["resolved"] = bool(set(row["chunk_ids"]) & superseded)
                    result["related_notes"].append(note_payload)
            result["potential_conflicts"].extend(
                {**conflict, "group": group.name} for conflict in _potential_conflicts(visible_rows)
            )
        if toc and not result["sections"]:
            raise RuleSearchError("rules_unavailable", 404)
        return result


def read_toc(engine, options):
    return _read(engine, options, toc=True)


def search(engine, options, query, limit=5):
    if not isinstance(query, str) or not query.strip() or len(query) > 1000 or not 1 <= limit <= 20:
        raise RuleSearchError("invalid_rule_query")
    return _read(engine, options, query=query.strip(), limit=limit)


def read_sections(engine, options, section_ids):
    if not 1 <= len(section_ids) <= 24:
        raise RuleSearchError("invalid_rule_sections")
    return _read(engine, options, section_ids=section_ids)


def validate_configuration(engine, options):
    with public_snapshot(engine) as (connection, revision):
        if revision is None:
            raise RuleSearchError("rules_unavailable", 404)
        _, _, groups, issues = _scope(connection, revision, revision, options)
        return {
            "enabled_expansion_ids": list(groups[0].expansion_ids),
            "revision": revision,
            "scope_issues": issues,
        }


def pin_revision(engine):
    with public_snapshot(engine) as (_, revision):
        if revision is None:
            raise RuleSearchError("rules_unavailable", 404)
        return revision


# Duel has distinct library and deployed edition IDs. Do not match by prefix:
# other titles in either series may have different expansion semantics.
QUESTION_SCOPE_EDITIONS = frozenset({"splendor", "7-wonders-duel", "seven-wonders-duel"})


# Only use the original player question. A model's rewritten search terms
# cannot select an expansion or change the player's saved configuration.
_INQUIRY = re.compile(
    r"了解|咨询|問一下|问一下|想问|想知道|假如|假设|如果|以后加入|怎么|如何|能否|可以吗|有什么用|"
    r"规则|規則|扩展|扩充|擴展|擴充|[?？]|\b(?:how|what|can|could|if|about|expansion)\b",
    re.I,
)
_EXCLUDE = re.compile(
    r"(?:不(?:加入|加|用|算|带|含|考虑|開|开|启用|包括)|没(?:开|加|启用)|排除|"
    r"\b(?:without|exclude|excluding|not using)\b(?:\s+the)?)"
    r"\s*(?:扩展|扩充|擴展|擴充)?\s*[《「“\"]?$",
    re.I,
)
_COMPARE = re.compile(
    r"比较|对比|区别|差异|不同|比較|區別|\b(?:compare|versus|vs|difference)\b", re.I
)


def _named_expansion(question, rows, *, excluded=False):
    """Resolve one unambiguous catalog name, preferring a longer overlapping title."""
    text = question.casefold().replace("_", "-")
    names = defaultdict(set)
    for row in rows:
        key = row["expansion_id"]
        for name in (key, *row["titles"].values(), *row["aliases"]):
            name = name.strip().casefold().replace("_", "-")
            if len(name) >= 2:
                names[name].add(key)
    if not names:
        return None
    # Match longest first at the same position. Avoid treating "art" as
    # a reference to an expansion inside the word "start".
    patterns = [
        r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])" if name.isascii() else re.escape(name)
        for name in sorted(names, key=len, reverse=True)
    ]
    keys = set()
    for hit in re.finditer("|".join(patterns), text):
        if excluded and not _EXCLUDE.search(text[: hit.start()]):
            continue
        keys.update(names[hit[0]])
        if len(keys) > 1:
            return None
    return next(iter(keys), None)


def question_filters(engine, edition_id, revision, question, enabled, filters):
    """Resolve a named hypothetical before the first successful tool pins scope."""
    if edition_id not in QUESTION_SCOPE_EDITIONS or not question or engine is None:
        return {}
    parts = re.split(
        r"只想了解|只是想问|只想知道|想咨询|但想了解|只想问|"
        r"\b(?:curious about|just asking about)\b",
        question,
        flags=re.I,
    )
    target = parts[-1]
    # Explicit base-only requests temporarily exclude all active expansions.
    if re.search(r"只(?:按|用|看|算)基[础礎]|仅按本体|只按本体|\bbase game only\b", target, re.I):
        return {
            "intent": "exclude" if enabled else "ruling",
            "excluded_expansion_ids": list(enabled),
            "query_expansion_ids": [],
        }
    if len(filters.get("query_expansion_ids") or []) > 1:
        return {}
    compare = bool(
        _COMPARE.search(target) and re.search(r"基础|基礎|本体|本體|\bbase\b", target, re.I)
    )
    if not (compare or filters.get("intent") == "inquiry" or _INQUIRY.search(question)):
        return {}
    # A preface such as "这局不加扩展，只想了解…" describes the current
    # table. A negative in the actual question still excludes the expansion.
    with public_snapshot(engine) as (connection, current):
        edition = edition_row(connection, revision, edition_id)
        if current is None or edition is None:
            return {}
        rows = list(_rows(connection, m.expansions, edition))
        key = _named_expansion(target, rows)
        negative = key and _named_expansion(target, rows, excluded=True) == key
    if not key:
        return {}
    if negative:
        if key not in enabled:
            return {}
        return {"intent": "exclude", "excluded_expansion_ids": [key], "query_expansion_ids": []}
    if not compare and (
        key in enabled
        or filters.get("intent") == "compare"
        or (
            len(parts) == 1
            and (filters.get("intent") == "exclude" or filters.get("excluded_expansion_ids"))
        )
    ):
        return {}
    return {
        "intent": "compare" if compare else "inquiry",
        "query_expansion_ids": [key],
        "excluded_expansion_ids": [],
    }


def resolve_rulesets(engine, edition_id, publication_revision, requested):
    """Map requested printing IDs or aliases to canonical ruleset IDs at the pinned revision."""
    if engine is None or not requested:
        return None
    with public_snapshot(engine) as (connection, current):
        if current is None:
            return None
        edition = edition_row(connection, publication_revision, edition_id)
        if edition is None or edition_row(connection, current, edition_id) is None:
            return None
        saved = {row["ruleset_id"]: row for row in _rows(connection, m.rulesets, edition)}
        try:
            return [row["ruleset_id"] for row in _match_rulesets(saved, requested)]
        except RuleSearchError:
            return None


def check_ruleset_unavailable(engine, edition_id, ruleset_id):
    """Return ruleset_unavailable context if the requested printing is absent on current head."""
    if engine is None or not edition_id or not ruleset_id:
        return None
    with public_snapshot(engine) as (connection, current):
        if current is None:
            return None
        edition = edition_row(connection, current, edition_id)
        if edition is None:
            return None
        saved = {row["ruleset_id"]: row for row in _rows(connection, m.rulesets, edition)}
        if not saved:
            return None
        try:
            _match_rulesets(saved, [ruleset_id])
        except RuleSearchError as error:
            if str(error) == "ruleset_unavailable":
                return error.context
        return None


def revalidate_citations(engine, scope, citations):
    """Check withdrawal against the current release before confirming a pinned result."""
    with public_snapshot(engine) as (connection, current):
        if current is None:
            return False
        edition = edition_row(connection, scope["publication_revision"], scope["edition_id"])
        if edition is None or edition_row(connection, current, scope["edition_id"]) is None:
            return False
        refs = [{"resource_id": c["resourceId"]} for c in citations if c.get("resourceId")]
        available = _references(connection, current, edition, refs)
        pinned = {
            row["id"]: row
            for row in _rows(connection, m.resources, edition)
            if row["ai_enabled"] or _reader_faq(row)
        }
        faq_items = None
        for citation in citations:
            key = citation.get("resourceId")
            if citation.get("faqItemId") or citation.get("documentType") == "faq":
                if key != f"{edition['id']}:derived:faq":
                    return False
            if not key:
                continue
            if key not in available or key not in pinned:
                return False
            if pinned[key]["file_sha256"] != citation.get("fileSha256"):
                return False
            if _reader_faq(pinned[key]):
                if faq_items is None:
                    faq_items = _faq_index(connection, edition, available)
                if not _valid_faq(citation, faq_items, scope):
                    return False
        return True


def _valid_faq(citation, faq_items, scope):
    revision = scope["publication_revision"]
    item = faq_items.get(citation.get("faqItemId"))
    if (
        not item
        or citation.get("publicationRevision") != revision
        or citation.get("documentType") != "faq"
        or citation.get("sourceType") != "faq"
        or (
            scope.get("answer_mode", "official_only") == "official_only"
            and item["authority"] != "official"
        )
        or citation.get("contentOrigin") != item["origin"]
        or citation.get("editionScope")
        != ("unknown" if item["rulesets"] == ["unknown"] else "verified")
        or (citation.get("rulesetId") or "unknown") not in item["rulesets"]
        or (
            scope.get("ruleset_id")
            and citation.get("rulesetId")
            and citation["rulesetId"] != scope["ruleset_id"]
        )
        or citation.get("expansionId")
    ):
        return False
    link = citation.get("permalink")
    if citation.get("url") != link:
        return False
    if not item["sources"]:
        return not link
    return link in item["sources"] and item["sources"][link] == (
        citation.get("sourceId"),
        citation.get("sourceAuthority"),
    )
