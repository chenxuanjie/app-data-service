"""Read-only retrieval from a prepared, versioned pilot index."""

import logging
import re
import unicodedata
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import HTTPException, Response
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

GAME_ID = "exploding-kittens"
PATH = "/v1/apps/board_game_agent/rules/evidence/search"
_MAX_INDEX_BYTES = 4 * 1024 * 1024
_LOG = logging.getLogger(__name__)
_NO_STORE = {"Cache-Control": "no-store"}
Identifier = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class EvidenceQuery(Contract):
    game_id: Identifier
    query: str = Field(min_length=1, max_length=2000, repr=False)
    ruleset_ids: list[Identifier] = Field(default_factory=list, max_length=8)


class RuleRevision(Contract):
    id: Identifier
    label: str = Field(min_length=1, max_length=100)


class IndexedRevision(RuleRevision):
    aliases: list[Annotated[str, StringConstraints(min_length=2, max_length=100)]] = Field(
        default_factory=list, max_length=32
    )


class Source(Contract):
    source_id: Identifier
    title: str = Field(min_length=1, max_length=240)
    url: str = Field(min_length=1, max_length=2048)
    language: str = Field(min_length=2, max_length=35)
    file_sha256: Digest
    page: int = Field(ge=1)

    @field_validator("url")
    @classmethod
    def public_https_url(cls, value: str) -> str:
        url = urlsplit(value)
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            raise ValueError("evidence requires a public HTTPS original")
        return value


class IndexedChunk(Contract):
    id: Identifier
    content: str = Field(min_length=1, max_length=3000)
    edition_ids: list[Identifier] = Field(min_length=1, max_length=8)
    ruleset_ids: list[Identifier] = Field(min_length=1, max_length=8)
    sources: list[Source] = Field(min_length=1, max_length=4)
    search_terms: list[Annotated[str, StringConstraints(min_length=1, max_length=100)]] = Field(
        default_factory=list, max_length=64
    )


class EvidenceIndex(Contract):
    protocol: Literal[1]
    game_id: Literal["exploding-kittens"]
    release_id: Digest
    revisions: list[IndexedRevision] = Field(min_length=1, max_length=8)
    chunks: list[IndexedChunk] = Field(min_length=1, max_length=1024)

    @model_validator(mode="after")
    def check_references(self):
        revision_ids = {revision.id for revision in self.revisions}
        if len(revision_ids) != len(self.revisions):
            raise ValueError("duplicate revision")
        if len({chunk.id for chunk in self.chunks}) != len(self.chunks):
            raise ValueError("duplicate chunk")
        if any(set(chunk.ruleset_ids) - revision_ids for chunk in self.chunks):
            raise ValueError("unresolved revision")
        return self


class EvidenceMatch(Contract):
    id: Identifier
    content: str
    edition_ids: list[Identifier]
    revisions: list[RuleRevision]
    sources: list[Source]


class EvidenceResult(Contract):
    protocol: Literal[1] = 1
    game_id: Literal["exploding-kittens"] = GAME_ID
    release_id: Digest
    matches: list[EvidenceMatch]


def _normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def _terms(value: str) -> frozenset[str]:
    terms = set(re.findall(r"[a-z0-9]+", value))
    for segment in re.findall(r"[\u3400-\u9fff]+", value):
        terms.update(segment[i : i + 2] for i in range(len(segment) - 1))
    return frozenset(terms)


class RuleEvidenceSearch:
    def __init__(self, index: EvidenceIndex):
        self.release_id = index.release_id
        self.revisions = {
            revision.id: RuleRevision(id=revision.id, label=revision.label)
            for revision in index.revisions
        }
        self.aliases = {
            revision.id: [
                re.compile(r"(?<![a-z0-9])" + re.escape(_normalize(alias)) + r"(?![a-z0-9])")
                for alias in revision.aliases
            ]
            for revision in index.revisions
        }
        self.entries = [
            (chunk, _terms(_normalize(chunk.content + " " + " ".join(chunk.search_terms))))
            for chunk in index.chunks
        ]

    def search(self, body: EvidenceQuery) -> EvidenceResult:
        normalized = _normalize(body.query)
        requested = set(body.ruleset_ids)
        if requested - self.revisions.keys():
            raise HTTPException(422, "ruleset_unavailable", headers=_NO_STORE)
        if not requested:
            requested = {
                key
                for key, patterns in self.aliases.items()
                if any(p.search(normalized) for p in patterns)
            }
        for key in requested:
            for pattern in self.aliases[key]:
                normalized = pattern.sub(" ", normalized)
        terms = _terms(normalized)
        ranked = []
        for chunk, chunk_terms in self.entries:
            applicable = set(chunk.ruleset_ids)
            if requested:
                applicable &= requested
            score = len(terms & chunk_terms)
            if applicable and score:
                ranked.append((-score, chunk.id, chunk, applicable))
        ranked.sort(key=lambda item: (item[0], item[1]))
        # Keep the highest hit from each relevant revision before filling the
        # remaining slots. This preserves evidence of differences between editions.
        covered = set()
        selected = []
        for item in ranked:
            if item[3] - covered:
                selected.append(item)
                covered.update(item[3])
        selected_ids = {item[1] for item in selected}
        selected.extend(item for item in ranked if item[1] not in selected_ids)
        return EvidenceResult(
            release_id=self.release_id,
            matches=[
                EvidenceMatch(
                    id=chunk.id,
                    content=chunk.content,
                    edition_ids=chunk.edition_ids,
                    revisions=[
                        self.revisions[key] for key in chunk.ruleset_ids if key in applicable
                    ],
                    sources=chunk.sources,
                )
                for _, _, chunk, applicable in selected[:8]
            ],
        )


def _load(root: str | None) -> RuleEvidenceSearch | None:
    if root is None:
        return None
    try:
        with (Path(root) / f"{GAME_ID}.json").open("rb") as file:
            data = file.read(_MAX_INDEX_BYTES + 1)
        if len(data) > _MAX_INDEX_BYTES:
            raise ValueError("evidence index exceeds byte limit")
        return RuleEvidenceSearch(EvidenceIndex.model_validate_json(data))
    except (OSError, ValueError) as error:
        _LOG.warning("Exploding Kittens rule evidence unavailable (%s)", type(error).__name__)
        return None


def install(router, runtime):
    settings = runtime.application_settings.get("board_game_agent", {})
    index = _load(settings.get("public_file_roots", {}).get("rule_evidence"))

    @router.post(PATH, response_model=EvidenceResult)
    def search(body: EvidenceQuery, response: Response) -> EvidenceResult:
        response.headers.update(_NO_STORE)
        if body.game_id != GAME_ID:
            raise HTTPException(404, "game_unavailable", headers=_NO_STORE)
        if index is None:
            raise HTTPException(503, "rule_evidence_unavailable", headers=_NO_STORE)
        return index.search(body)
