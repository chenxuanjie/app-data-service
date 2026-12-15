"""Read the same published rules used by the account Agent."""

from fastapi import HTTPException
from pydantic import Field

from . import rule_search as rules

PREFIX = "/v1/apps/board_game_agent/rules"


class Search(rules.RuleQuery):
    query: str = Field(min_length=1, max_length=1000)
    limit: int = Field(default=5, ge=1, le=20)


class Sections(rules.RuleQuery):
    section_ids: list[str] = Field(min_length=1, max_length=24)


def _call(operation, *args):
    try:
        return operation(*args)
    except rules.RuleSearchError as error:
        raise HTTPException(error.status, {"code": str(error), **error.context}) from error


def install(router, runtime):
    @router.post(PREFIX + "/toc")
    def toc(body: rules.RuleQuery):
        return _call(rules.read_toc, runtime.engine, body)

    @router.post(PREFIX + "/search")
    def search(body: Search):
        return _call(rules.search, runtime.engine, body, body.query, body.limit)

    @router.post(PREFIX + "/sections")
    def sections(body: Sections):
        return _call(rules.read_sections, runtime.engine, body, body.section_ids)
