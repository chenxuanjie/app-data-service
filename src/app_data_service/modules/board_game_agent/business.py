"""Bounded, idempotent board-game commands; server derives actor and application."""

import base64
import hashlib
import json
import re
from datetime import UTC, datetime
from typing import Literal

import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy.dialects.postgresql import distinct_on, insert

from app_data_service.models import Dataset, User
from app_data_service.mutation_receipts import apply_once

from .community_media import MEDIA_ID_RE, media_urls
from .models import (
    PERSONAL,
    comment_media,
    comments,
    community_media,
    likes,
    preferences,
    public_changes,
    receipts,
)

EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
COMMENT_ID_RE = re.compile(r"^c[a-f0-9]{32}$")


def re_slug(value):
    return isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", value)


def public_counts(connection):
    return connection.scalar(sa.text("SELECT board_game_agent.public_counts()"))


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=200, pattern=r"^[^\x00]+$")

    @field_validator("*")
    @classmethod
    def valid_text(cls, value):
        def check(item, depth=0):
            if depth > 20 or isinstance(item, str) and "\x00" in item:
                raise ValueError("Invalid record text or structure")
            if isinstance(item, dict):
                for key, entry in item.items():
                    check(key, depth + 1)
                    check(entry, depth + 1)
            elif isinstance(item, list):
                for entry in item:
                    check(entry, depth + 1)

        check(value)
        return value


class Favorite(Record):
    game_slug: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,127}$")
    created_at: AwareDatetime


class Recent(Record):
    game_slug: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,127}$")
    visited_at: AwareDatetime


class Preference(Record):
    id: Literal["profile"] = "profile"
    nickname: str = Field(default="", max_length=80)
    voice_reply_enabled: bool = False
    assistant_mode: Literal["text_and_dictation", "realtime_voice"] = "text_and_dictation"
    game_answer_mode: Literal[
        "knowledge_only",
        "knowledge_then_direct",
        "official_only",
        "library_all",
        "smart_supplement",
    ] = "smart_supplement"
    global_answer_mode: Literal[
        "knowledge_only",
        "knowledge_then_direct",
        "official_only",
        "library_all",
        "smart_supplement",
    ] = "smart_supplement"
    use_game_knowledge: bool = False
    account_ai_model: str = Field(default="", pattern=r"^$|^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
    account_ai_reasoning_effort: Literal[
        "automatic", "none", "low", "medium", "high", "xhigh", "max"
    ] = "low"
    account_ai_response_speed: Literal["automatic", "standard", "fast"] = "standard"
    activity_read_catalog_revision: int = Field(default=0, ge=0)
    activity_read_at: AwareDatetime | None = None


class Conversation(Record):
    title: str = Field(max_length=200)
    scope: Literal["global", "game"]
    game_id: str | None = Field(default=None, max_length=200)
    created_at: AwareDatetime
    modified_at: AwareDatetime
    opened: bool = True


class Message(Record):
    conversation_id: str = Field(min_length=1, max_length=200)
    role: Literal["user", "assistant"]
    content: str = Field(max_length=512000)
    created_at: AwareDatetime
    state: Literal["complete", "failed"] = "complete"
    source: str | None = Field(default=None, max_length=80)
    citations: list[dict] = Field(default_factory=list, max_length=200)
    evidence: list[dict] = Field(default_factory=list, max_length=200)
    can_retry: bool = False
    retry_prompt: str | None = Field(default=None, max_length=512000)


class Vote(Record):
    campaign: str = Field(min_length=1, max_length=100, pattern=r"^[a-zA-Z0-9_-]+$")
    game_slug: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,127}$")


RECORDS = dict(
    zip(PERSONAL, (Favorite, Recent, Preference, Conversation, Message, Vote), strict=True)
)


class Mutation(Record):
    entity: Literal[
        "favorites", "recent_games", "preferences", "conversations", "messages", "votes"
    ]
    record_id: str = Field(min_length=1, max_length=200)
    record: dict | None
    changed_fields: list[str] | None = Field(
        default=None, min_length=1, max_length=len(Preference.model_fields) - 1
    )


class Upload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset_id: str = Field(min_length=1, max_length=200)
    mutations: list[Mutation] = Field(min_length=1, max_length=100)


def visible_dataset(connection, dataset_id):
    if not connection.scalar(
        sa.select(Dataset.id).where(Dataset.id == dataset_id, Dataset.app_id == "board_game_agent")
    ):
        raise HTTPException(404, "dataset_unavailable")


def receipt(connection, actor, identifier, payload, apply, *, legacy_payload=None):
    return apply_once(
        connection,
        receipts,
        actor,
        identifier,
        payload,
        apply,
        lock_key=713,
        legacy_payload=legacy_payload,
    )


def upload(connection, actor, body):
    visible_dataset(connection, body.dataset_id)
    results = []
    for mutation in body.mutations:

        def apply(mutation=mutation):
            table = PERSONAL[mutation.entity]
            predicate = (table.c.dataset_id == body.dataset_id, table.c.id == mutation.record_id)
            old = (
                connection.execute(sa.select(table).where(*predicate).with_for_update())
                .mappings()
                .one_or_none()
            )
            now = datetime.now(UTC)
            if mutation.record is None:
                if old:
                    connection.execute(
                        table.update()
                        .where(*predicate)
                        .values(deleted_at=now, updated_at=now, row_version=table.c.row_version + 1)
                    )
                return {
                    "id": mutation.id,
                    "status": "applied",
                    "version": old["row_version"] + 1 if old else 0,
                }
            record = RECORDS[mutation.entity].model_validate(mutation.record)
            if record.id != mutation.record_id:
                raise HTTPException(422, "record_identity_mismatch")
            if mutation.entity in ("favorites", "recent_games") and record.id != record.game_slug:
                raise HTTPException(422, "record_identity_mismatch")
            if mutation.entity == "votes" and record.id != f"{record.campaign}|{record.game_slug}":
                raise HTTPException(422, "record_identity_mismatch")
            if mutation.entity == "messages" and not record.id.startswith(
                record.conversation_id + "|"
            ):
                raise HTTPException(422, "record_identity_mismatch")
            values = record.model_dump()
            if mutation.changed_fields is not None:
                allowed = set(Preference.model_fields) - {"id"}
                if mutation.entity != "preferences" or not set(mutation.changed_fields) <= allowed:
                    raise HTTPException(422, "preference_fields_invalid")
                current = (
                    Preference().model_dump()
                    if old is None
                    else {key: old[key] for key in Preference.model_fields}
                )
                values = {**current, **{key: values[key] for key in mutation.changed_fields}}
            if mutation.entity == "preferences" and old is not None:
                values["activity_read_catalog_revision"] = max(
                    int(old["activity_read_catalog_revision"] or 0),
                    int(values.get("activity_read_catalog_revision") or 0),
                )
                old_read_at = old["activity_read_at"]
                new_read_at = values.get("activity_read_at")
                if old_read_at is not None and (new_read_at is None or old_read_at > new_read_at):
                    values["activity_read_at"] = old_read_at
            version = old["row_version"] + 1 if old else 1
            values.update(
                dataset_id=body.dataset_id, row_version=version, updated_at=now, deleted_at=None
            )
            statement = insert(table).values(**values)
            connection.execute(
                statement.on_conflict_do_update(
                    index_elements=[table.c.dataset_id, table.c.id], set_=values
                )
            )
            return {"id": mutation.id, "status": "applied", "version": version}

        results.append(
            receipt(
                connection,
                actor,
                mutation.id,
                {"dataset_id": body.dataset_id, **mutation.model_dump()},
                apply,
            )
        )
    return {"results": results}


def public_actor(identifier):
    return hashlib.sha256(f"board_game_agent.public.v1|{identifier}".encode()).hexdigest()


class Mention(BaseModel):
    model_config = ConfigDict(extra="forbid")
    author_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    nickname: str = Field(min_length=1, max_length=40)
    start: int = Field(ge=0, le=999)


class CommunityCommand(Record):
    mentions: list[Mention] = Field(default_factory=list, max_length=5)
    action: Literal["publish", "edit", "delete", "vote"]
    game_slug: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,127}$")
    comment_id: str = Field(pattern=r"^c[a-f0-9]{32}$")
    body: str = Field(default="", max_length=1000)
    rating: int | None = Field(default=None, ge=1, le=10)
    parent_id: str | None = Field(default=None, pattern=r"^c[a-f0-9]{32}$")
    media_ids: list[str] = Field(default_factory=list, max_length=9)
    is_spoiler: bool = False
    vote: Literal[-1, 0, 1] = 0

    @model_validator(mode="before")
    @classmethod
    def upgrade_legacy_like(cls, value):
        if not isinstance(value, dict) or ("active" not in value and value.get("action") != "like"):
            return value
        data = value.copy()
        active = data.pop("active", False)
        if type(active) is not bool or data.keys() & {
            "media_ids",
            "vote",
            "mentions",
            "is_spoiler",
        }:
            raise ValueError("Invalid legacy comment command")
        if data.get("action") == "like":
            data.update(action="vote", vote=int(active))
        elif active or data.get("action") not in ("publish", "delete"):
            raise ValueError("Unexpected legacy active flag")
        return data

    @field_validator("media_ids")
    @classmethod
    def valid_media_ids(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Duplicate media IDs are not allowed")
        for media_id in value:
            if not isinstance(media_id, str) or not MEDIA_ID_RE.fullmatch(media_id):
                raise ValueError("Invalid media ID")
        return value


def checked_mentions(connection, body, actor, previous=()):
    if not body.mentions:
        return []
    existing = {(m["author_id"], m["nickname"]) for m in previous}
    players = dict(
        connection.execute(
            sa.text(
                "SELECT author_id,nickname FROM board_game_agent.players "
                "WHERE author_id=ANY(:ids) AND user_id<>:actor"
            ),
            {"ids": [m.author_id for m in body.mentions], "actor": actor},
        ).all()
    )
    text = body.body.strip()
    end = 0
    result = []
    for mention in sorted(body.mentions, key=lambda m: m.start):
        token = "@" + mention.nickname
        if (
            mention.start < end
            or not text.startswith(token, mention.start)
            or (
                players.get(mention.author_id) != mention.nickname
                and (mention.author_id, mention.nickname) not in existing
            )
        ):
            raise HTTPException(422, "comment_mention_invalid")
        end = mention.start + len(token)
        result.append(mention.model_dump())
    return result


def community_command(connection, actor, body: CommunityCommand):
    def apply():
        query = sa.select(comments).where(comments.c.id == body.comment_id)
        target = connection.execute(query).mappings().one_or_none()
        # The public read policy allows seeing others' comments, but only owners
        # can lock them. Preserve the explicit not-owned error for other users.
        if body.action in ("edit", "delete") and target and target["user_id"] == actor:
            target = connection.execute(query.with_for_update()).mappings().one_or_none()
        now = datetime.now(UTC)
        if body.action == "publish":
            text = body.body.strip()
            if target is not None:
                raise HTTPException(409, "comment_rejected")
            if not text and not body.media_ids:
                raise HTTPException(422, "comment_rejected")
            parent = None
            if body.parent_id:
                parent = (
                    connection.execute(sa.select(comments).where(comments.c.id == body.parent_id))
                    .mappings()
                    .one_or_none()
                )
                if parent is None or parent["deleted_at"] or parent["game_slug"] != body.game_slug:
                    raise HTTPException(409, "comment_parent_unavailable")
                if body.rating is not None:
                    raise HTTPException(422, "comment_rating_not_allowed")
            if body.media_ids:
                owned_media = (
                    connection.execute(
                        sa.select(community_media.c.id, community_media.c.attached_at)
                        .where(
                            community_media.c.id.in_(body.media_ids),
                            community_media.c.user_id == actor,
                        )
                        .with_for_update()
                    )
                    .mappings()
                    .all()
                )
                if len(owned_media) != len(body.media_ids) or any(
                    row["attached_at"] is not None for row in owned_media
                ):
                    raise HTTPException(409, "comment_media_unavailable")
            nickname = connection.scalar(
                sa.select(preferences.c.nickname)
                .join(Dataset, preferences.c.dataset_id == Dataset.id)
                .where(Dataset.owner_id == actor, preferences.c.deleted_at.is_(None))
            )
            alias = connection.scalar(
                sa.text("SELECT nickname FROM board_game_agent.players WHERE user_id=:actor"),
                {"actor": actor},
            )
            name = (
                alias
                or nickname
                or connection.scalar(sa.select(User.display_name).where(User.id == actor))
            )
            connection.execute(
                comments.insert().values(
                    id=body.comment_id,
                    user_id=actor,
                    game_slug=body.game_slug,
                    author_name=(name or "玩家")[:80],
                    body=text,
                    mentions=checked_mentions(connection, body, actor),
                    rating=body.rating,
                    parent_id=body.parent_id,
                    root_id=(parent["root_id"] or parent["id"]) if parent else None,
                    is_spoiler=body.is_spoiler,
                    media_count=len(body.media_ids),
                )
            )
            if body.media_ids:
                connection.execute(
                    comment_media.insert(),
                    [
                        {"comment_id": body.comment_id, "media_id": media_id, "position": index}
                        for index, media_id in enumerate(body.media_ids)
                    ],
                )
                connection.execute(
                    community_media.update()
                    .where(
                        community_media.c.id.in_(body.media_ids),
                        community_media.c.user_id == actor,
                    )
                    .values(attached_at=now)
                )
        elif body.action == "edit":
            if target is None or target["game_slug"] != body.game_slug:
                raise HTTPException(404, "comment_unavailable")
            if target["user_id"] != actor:
                raise HTTPException(403, "comment_not_owned")
            if target["deleted_at"] is not None:
                raise HTTPException(409, "comment_deleted")
            if body.rating is not None:
                raise HTTPException(422, "comment_rating_locked")
            if body.media_ids:
                raise HTTPException(422, "comment_media_locked")
            if body.parent_id is not None:
                raise HTTPException(422, "comment_edit_invalid")
            text = body.body.strip()
            if not text and target["media_count"] == 0:
                raise HTTPException(422, "comment_rejected")
            connection.execute(
                comments.update()
                .where(comments.c.id == body.comment_id)
                .values(
                    body=text,
                    mentions=checked_mentions(connection, body, actor, target["mentions"]),
                    is_spoiler=body.is_spoiler,
                    edited_at=now,
                )
            )
        elif body.action == "delete":
            if target is None or target["game_slug"] != body.game_slug:
                raise HTTPException(404, "comment_unavailable")
            if target["user_id"] != actor:
                raise HTTPException(403, "comment_not_owned")
            if target["deleted_at"] is None:
                connection.execute(
                    comment_media.delete().where(comment_media.c.comment_id == body.comment_id)
                )
                connection.execute(
                    comments.update()
                    .where(comments.c.id == body.comment_id)
                    .values(
                        deleted_at=now,
                        body="",
                        mentions=[],
                        rating_withdrawn=target["rating"] is not None,
                        rating=None,
                        media_count=0,
                        is_spoiler=False,
                    )
                )
        else:
            if target is None or target["game_slug"] != body.game_slug:
                raise HTTPException(404, "comment_unavailable")
            if target["deleted_at"] is not None:
                raise HTTPException(409, "comment_deleted")
            connection.execute(
                insert(likes)
                .values(comment_id=body.comment_id, user_id=actor, vote=body.vote)
                .on_conflict_do_update(
                    index_elements=[likes.c.comment_id, likes.c.user_id],
                    set_={"vote": body.vote},
                )
            )
        return {"id": body.id, "status": "applied"}

    payload = body.model_dump()
    if not body.mentions:
        payload.pop("mentions")  # Preserve the receipt fingerprint for pre-upgrade queues.
    # The offline client upgrades like/active to vote/0..1 before replaying.
    # Only requests exactly representable by the old schema may use that digest.
    legacy = None
    if (
        not body.mentions
        and not body.media_ids
        and not body.is_spoiler
        and (
            (body.action in ("publish", "delete") and body.vote == 0)
            or (body.action == "vote" and body.vote in (0, 1))
        )
    ):
        legacy = {k: v for k, v in payload.items() if k not in ("vote", "is_spoiler", "media_ids")}
        legacy["active"] = body.vote == 1
        if body.action == "vote":
            legacy["action"] = "like"
    return receipt(connection, actor, body.id, payload, apply, legacy_payload=legacy)


def _encode_cursor(values: list) -> str:
    return base64.urlsafe_b64encode(json.dumps(values, separators=(",", ":")).encode()).decode()


def _decode_cursor(value: str, expected_len: int) -> list:
    try:
        decoded = json.loads(base64.urlsafe_b64decode(value))
        if not isinstance(decoded, list) or len(decoded) != expected_len:
            raise ValueError()
        return decoded
    except (ValueError, TypeError) as error:
        raise HTTPException(422, "comment_cursor_invalid") from error


def _load_media_map(connection, comment_ids: list[str]) -> dict[str, list[dict]]:
    if not comment_ids:
        return {}
    rows = (
        connection.execute(
            sa.select(
                comment_media.c.comment_id,
                community_media.c.id,
                community_media.c.width,
                community_media.c.height,
                community_media.c.mime_type,
            )
            .select_from(
                comment_media.join(
                    community_media, community_media.c.id == comment_media.c.media_id
                )
            )
            .where(comment_media.c.comment_id.in_(comment_ids))
            .order_by(comment_media.c.comment_id, comment_media.c.position.asc())
        )
        .mappings()
        .all()
    )
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        grouped.setdefault(row["comment_id"], []).append(
            {
                "id": row["id"],
                "width": row["width"],
                "height": row["height"],
                "mime_type": row["mime_type"],
                **media_urls(row["id"]),
            }
        )
    return grouped


def _load_my_votes(connection, actor: str | None, comment_ids: list[str]) -> dict[str, int]:
    if not actor or not comment_ids:
        return {}
    return dict(
        connection.execute(
            sa.select(likes.c.comment_id, likes.c.vote).where(
                likes.c.user_id == actor,
                likes.c.comment_id.in_(comment_ids),
            )
        ).all()
    )


def _load_parent_authors(connection, rows: list) -> dict[str, str | None]:
    parent_ids = {
        r["parent_id"]
        for r in rows
        if r["parent_id"] is not None and r["parent_id"] != r["root_id"]
    }
    if not parent_ids:
        return {}
    parents = (
        connection.execute(
            sa.select(comments.c.id, comments.c.author_name, comments.c.deleted_at).where(
                comments.c.id.in_(parent_ids)
            )
        )
        .mappings()
        .all()
    )
    return {p["id"]: (None if p["deleted_at"] is not None else p["author_name"]) for p in parents}


def _serialize_comment(
    row,
    *,
    like_count: int,
    my_vote: int,
    media: list[dict],
    parent_author: str | None = None,
    reply_count: int | None = None,
    preview_replies: list[dict] | None = None,
) -> dict:
    deleted = row["deleted_at"] is not None
    entry = {
        "id": row["id"],
        "author_id": public_actor(row["user_id"]),
        "game_slug": row["game_slug"],
        "author": "" if deleted else row["author_name"],
        "text": "" if deleted else row["body"],
        "mentions": [] if deleted else row["mentions"],
        "rating": None if deleted else row["rating"],
        "parent_id": row["parent_id"],
        "root_id": row["root_id"],
        "created_at": row["created_at"],
        "edited_at": None if deleted else row["edited_at"],
        "is_spoiler": False if deleted else bool(row["is_spoiler"]),
        "pinned_at": None if deleted else row["pinned_at"],
        "deleted": deleted,
        "likes": 0 if deleted else int(like_count),
        "my_vote": 0 if deleted else int(my_vote),
        "liked_by_me": False if deleted else my_vote == 1,
        "media": [] if deleted else media,
    }
    if row["root_id"] is not None:
        entry["parent_author"] = parent_author
    if reply_count is not None:
        entry["reply_count"] = reply_count
    if preview_replies is not None:
        entry["preview_replies"] = preview_replies
    return entry


def _game_ratings(connection, game: str) -> dict:
    heads = (
        sa.select(comments.c.user_id, comments.c.rating, comments.c.deleted_at)
        .ext(distinct_on(comments.c.user_id))
        .where(
            comments.c.game_slug == game,
            comments.c.root_id.is_(None),
            sa.or_(comments.c.rating.is_not(None), comments.c.rating_withdrawn),
        )
        .order_by(comments.c.user_id, comments.c.created_at.desc(), comments.c.id.desc())
        .subquery()
    )
    distribution = dict(
        connection.execute(
            sa.select(heads.c.rating, sa.func.count())
            .where(heads.c.deleted_at.is_(None))
            .group_by(heads.c.rating)
        ).all()
    )
    count = sum(distribution.values())
    return {
        "count": count,
        "average": sum(k * v for k, v in distribution.items()) / count if count else None,
        "distribution": {str(i): distribution.get(i, 0) for i in range(1, 11)},
    }


def feed(
    connection,
    game: str,
    actor: str | None,
    *,
    sort: Literal["hot", "latest"] = "hot",
    filter_by: Literal["all", "photos", "high", "low"] = "all",
    rating_min: int | None = None,
    rating_max: int | None = None,
    cursor: str | None = None,
    limit: int = 20,
):
    if rating_min is not None and rating_max is not None and rating_min > rating_max:
        raise HTTPException(422, "comment_filter_invalid")

    version = (
        connection.scalar(
            sa.select(public_changes.c.comments_version).where(public_changes.c.id == game)
        )
        or 0
    )
    fingerprint = hashlib.sha256(
        repr((game, sort, filter_by, rating_min, rating_max)).encode()
    ).hexdigest()[:16]

    reply_alias = comments.alias("live_reply")
    has_live_replies = sa.exists(
        sa.select(1).where(
            reply_alias.c.game_slug == game,
            reply_alias.c.root_id == comments.c.id,
            reply_alias.c.deleted_at.is_(None),
        )
    )

    base_predicates = [comments.c.game_slug == game, comments.c.root_id.is_(None)]
    filtered = filter_by != "all" or rating_min is not None or rating_max is not None
    if filtered:
        base_predicates.append(comments.c.deleted_at.is_(None))
        if filter_by == "photos":
            base_predicates.append(comments.c.media_count > 0)
        elif filter_by == "high":
            base_predicates.append(comments.c.rating >= 8)
        elif filter_by == "low":
            base_predicates.append(comments.c.rating <= 6)
        if rating_min is not None:
            base_predicates.append(comments.c.rating >= rating_min)
        if rating_max is not None:
            base_predicates.append(comments.c.rating <= rating_max)
    else:
        base_predicates.append(sa.or_(comments.c.deleted_at.is_(None), has_live_replies))

    total_count = int(
        connection.scalar(
            sa.select(sa.func.count())
            .select_from(comments)
            .where(*base_predicates, comments.c.deleted_at.is_(None))
        )
        or 0
    )

    lc = (
        sa.func.board_game_agent.like_counts(game)
        .table_valued("comment_id", "n", joins_implicitly=False)
        .alias("lc")
    )
    like_count_expr = sa.cast(sa.func.coalesce(lc.c.n, 0), sa.BigInteger)
    is_pinned_expr = comments.c.pinned_at.is_not(None)
    pinned_ts_expr = sa.func.coalesce(comments.c.pinned_at, EPOCH_UTC)

    predicates = list(base_predicates)
    if cursor:
        expected = 7 if sort == "hot" else 6
        parts = _decode_cursor(cursor, expected)
        try:
            if parts[0] != fingerprint or not isinstance(parts[1], bool):
                raise ValueError()
            if parts[-1] != version:
                raise HTTPException(409, "comment_page_changed")
            pinned_flag = parts[1]
            pinned_ts = datetime.fromisoformat(parts[2])
            if not pinned_ts.tzinfo:
                raise ValueError()
            if sort == "hot":
                if type(parts[3]) is not int or parts[3] < 0:
                    raise ValueError()
                cursor_likes = parts[3]
                created_ts = datetime.fromisoformat(parts[4])
                identifier = parts[5]
                if not created_ts.tzinfo or not COMMENT_ID_RE.fullmatch(str(identifier)):
                    raise ValueError()
                predicates.append(
                    sa.tuple_(
                        is_pinned_expr,
                        pinned_ts_expr,
                        like_count_expr,
                        comments.c.created_at,
                        comments.c.id,
                    )
                    < (pinned_flag, pinned_ts, cursor_likes, created_ts, identifier)
                )
            else:
                created_ts = datetime.fromisoformat(parts[3])
                identifier = parts[4]
                if not created_ts.tzinfo or not COMMENT_ID_RE.fullmatch(str(identifier)):
                    raise ValueError()
                predicates.append(
                    sa.tuple_(
                        is_pinned_expr,
                        pinned_ts_expr,
                        comments.c.created_at,
                        comments.c.id,
                    )
                    < (pinned_flag, pinned_ts, created_ts, identifier)
                )
        except (ValueError, TypeError) as error:
            raise HTTPException(422, "comment_cursor_invalid") from error

    order_by = (
        (
            is_pinned_expr.desc(),
            pinned_ts_expr.desc(),
            like_count_expr.desc(),
            comments.c.created_at.desc(),
            comments.c.id.desc(),
        )
        if sort == "hot"
        else (
            is_pinned_expr.desc(),
            pinned_ts_expr.desc(),
            comments.c.created_at.desc(),
            comments.c.id.desc(),
        )
    )

    rows = (
        connection.execute(
            sa.select(comments, like_count_expr.label("like_count"))
            .select_from(comments.outerjoin(lc, lc.c.comment_id == comments.c.id))
            .where(*predicates)
            .order_by(*order_by)
            .limit(limit + 1)
        )
        .mappings()
        .all()
    )
    more = len(rows) > limit
    rows = rows[:limit]
    root_ids = [r["id"] for r in rows]

    reply_counts: dict[str, int] = {}
    preview_rows: list = []
    if root_ids:
        reply_counts = dict(
            connection.execute(
                sa.select(comments.c.root_id, sa.func.count())
                .where(
                    comments.c.game_slug == game,
                    comments.c.root_id.in_(root_ids),
                    comments.c.deleted_at.is_(None),
                )
                .group_by(comments.c.root_id)
            ).all()
        )
        ranked = (
            sa.select(
                comments,
                sa.func.row_number()
                .over(
                    partition_by=comments.c.root_id,
                    order_by=(comments.c.created_at.asc(), comments.c.id.asc()),
                )
                .label("rn"),
            )
            .where(
                comments.c.game_slug == game,
                comments.c.root_id.in_(root_ids),
                comments.c.deleted_at.is_(None),
            )
            .subquery()
        )
        preview_rows = (
            connection.execute(
                sa.select(ranked)
                .where(ranked.c.rn <= 2)
                .order_by(ranked.c.root_id, ranked.c.created_at.asc(), ranked.c.id.asc())
            )
            .mappings()
            .all()
        )

    all_ids = root_ids + [r["id"] for r in preview_rows]
    preview_like_counts: dict[str, int] = {}
    if preview_rows:
        preview_like_counts = dict(
            connection.execute(
                sa.text(
                    "SELECT comment_id, n FROM board_game_agent.like_counts(:game) "
                    "WHERE comment_id = ANY(:ids)"
                ),
                {"game": game, "ids": [r["id"] for r in preview_rows]},
            ).all()
        )
    media_map = _load_media_map(connection, all_ids)
    my_votes = _load_my_votes(connection, actor, all_ids)
    parent_authors = _load_parent_authors(connection, preview_rows)

    previews_by_root: dict[str, list[dict]] = {}
    for reply in preview_rows:
        previews_by_root.setdefault(reply["root_id"], []).append(
            _serialize_comment(
                reply,
                like_count=preview_like_counts.get(reply["id"], 0),
                my_vote=my_votes.get(reply["id"], 0),
                media=media_map.get(reply["id"], []),
                parent_author=parent_authors.get(reply["parent_id"]),
            )
        )

    entries = [
        _serialize_comment(
            row,
            like_count=row["like_count"],
            my_vote=my_votes.get(row["id"], 0),
            media=media_map.get(row["id"], []),
            reply_count=int(reply_counts.get(row["id"], 0)),
            preview_replies=previews_by_root.get(row["id"], []),
        )
        for row in rows
    ]

    next_cursor = None
    if more and rows:
        last = rows[-1]
        pinned_flag = last["pinned_at"] is not None
        pinned_iso = (last["pinned_at"] or EPOCH_UTC).isoformat()
        if sort == "hot":
            next_cursor = _encode_cursor(
                [
                    fingerprint,
                    pinned_flag,
                    pinned_iso,
                    int(last["like_count"]),
                    last["created_at"].isoformat(),
                    last["id"],
                    version,
                ]
            )
        else:
            next_cursor = _encode_cursor(
                [
                    fingerprint,
                    pinned_flag,
                    pinned_iso,
                    last["created_at"].isoformat(),
                    last["id"],
                    version,
                ]
            )

    my_root_comment_id = (
        connection.scalar(
            sa.select(comments.c.id)
            .where(
                comments.c.game_slug == game,
                comments.c.root_id.is_(None),
                comments.c.user_id == actor,
                comments.c.deleted_at.is_(None),
            )
            .order_by(comments.c.created_at.desc(), comments.c.id.desc())
            .limit(1)
        )
        if actor
        else None
    )

    return {
        "comments": entries,
        "total_count": total_count,
        "ratings": _game_ratings(connection, game),
        "my_root_comment_id": my_root_comment_id,
        "next_cursor": next_cursor,
    }


def replies_feed(
    connection,
    game: str,
    root_id: str,
    actor: str | None,
    *,
    focus_ids: list[str] | None = None,
    cursor: str | None = None,
    limit: int = 20,
):
    if not COMMENT_ID_RE.fullmatch(root_id):
        raise HTTPException(404, "comment_unavailable")
    root = (
        connection.execute(
            sa.select(comments).where(
                comments.c.id == root_id,
                comments.c.game_slug == game,
                comments.c.root_id.is_(None),
            )
        )
        .mappings()
        .one_or_none()
    )
    if root is None:
        raise HTTPException(404, "comment_unavailable")

    predicates = [
        comments.c.game_slug == game,
        comments.c.root_id == root_id,
        comments.c.deleted_at.is_(None),
    ]
    total_count = int(
        connection.scalar(sa.select(sa.func.count()).select_from(comments).where(*predicates)) or 0
    )
    if focus_ids is not None:
        predicates.append(comments.c.id.in_(focus_ids))
    if cursor:
        parts = _decode_cursor(cursor, 2)
        try:
            created_ts = datetime.fromisoformat(parts[0])
            identifier = parts[1]
            if not created_ts.tzinfo or not COMMENT_ID_RE.fullmatch(str(identifier)):
                raise ValueError()
            predicates.append(
                sa.tuple_(comments.c.created_at, comments.c.id) > (created_ts, identifier)
            )
        except (ValueError, TypeError) as error:
            raise HTTPException(422, "comment_cursor_invalid") from error

    rows = (
        connection.execute(
            sa.select(comments)
            .where(*predicates)
            .order_by(comments.c.created_at.asc(), comments.c.id.asc())
            .limit(limit + 1)
        )
        .mappings()
        .all()
    )
    more = len(rows) > limit
    rows = rows[:limit]

    all_ids = [root_id, *[r["id"] for r in rows]]
    like_map = dict(
        connection.execute(
            sa.text(
                "SELECT comment_id, n FROM board_game_agent.like_counts(:game) "
                "WHERE comment_id = ANY(:ids)"
            ),
            {"game": game, "ids": all_ids},
        ).all()
    )
    media_map = _load_media_map(connection, all_ids)
    my_votes = _load_my_votes(connection, actor, all_ids)
    parent_authors = _load_parent_authors(connection, rows)

    serialized_root = _serialize_comment(
        root,
        like_count=like_map.get(root_id, 0),
        my_vote=my_votes.get(root_id, 0),
        media=media_map.get(root_id, []),
        reply_count=total_count,
    )
    serialized_replies = [
        _serialize_comment(
            row,
            like_count=like_map.get(row["id"], 0),
            my_vote=my_votes.get(row["id"], 0),
            media=media_map.get(row["id"], []),
            parent_author=parent_authors.get(row["parent_id"]),
        )
        for row in rows
    ]
    next_cursor = (
        _encode_cursor([rows[-1]["created_at"].isoformat(), rows[-1]["id"]])
        if more and rows
        else None
    )
    return {
        "root_id": root_id,
        "root": serialized_root,
        "total_count": total_count,
        "replies": serialized_replies,
        "next_cursor": next_cursor,
    }
