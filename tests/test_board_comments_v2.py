import io
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from PIL import Image
from sqlalchemy.exc import DBAPIError
from test_board_game_business import BASE, auth, login
from test_sessions import authenticated as authenticated_fixture

from app_data_service.modules.board_game_agent.business import public_actor
from app_data_service.modules.board_game_agent.community_media import cleanup_orphan_media
from app_data_service.modules.board_game_agent.models import (
    comment_media,
    comments,
    community_media,
)
from app_data_service.modules.registry import installed_applications
from app_data_service.store import user_transaction


@pytest.fixture
def media_env(db, tmp_path):
    media_dir = tmp_path / "community-media"
    media_dir.mkdir()
    gen = authenticated_fixture.__wrapped__(db)
    client, _, _, _ = next(gen)
    try:
        settings = installed_applications().validate_settings(
            {"board_game_agent": {"public_file_roots": {"community_media": str(media_dir)}}}
        )
        client.app.state.runtime.application_settings.update(settings)
        yield client, media_dir
    finally:
        try:
            next(gen)
        except StopIteration:
            pass


def _jpeg_with_exif(width=3000, height=1500, *, orientation=6) -> bytes:
    image = Image.new("RGB", (width, height), color=(190, 95, 55))
    exif = Image.Exif()
    exif[274] = orientation  # 90 deg CW -> transposed dimensions swap width/height
    exif[271] = "SecretCameraMake"
    exif[34853] = {1: "N", 2: (37.0, 46.0, 29.0)}  # Real GPSInfo IFD
    buf = io.BytesIO()
    image.save(buf, format="JPEG", exif=exif, quality=85)
    return buf.getvalue()


def _png_bytes(width=120, height=90, color=(40, 120, 200, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (width, height), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _animated_gif_bytes() -> bytes:
    frames = [
        Image.new("RGB", (64, 48), color=(255, 0, 0)),
        Image.new("RGB", (64, 48), color=(0, 255, 0)),
    ]
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=80, loop=0)
    return buf.getvalue()


GUEST = {"X-App-ID": "board_game_agent"}


def _cmd(client, account, **payload):
    body = {"id": str(uuid4()), **payload}
    return client.post(BASE + "/community/commands", headers=auth(account), json=body)


def test_media_upload_pillow_sanitization_access_control_and_orphan_cleanup(media_env, db):
    client, media_dir = media_env
    alice, bob = login(client, "alice"), login(client, "bob")

    # Reject unauthenticated and invalid payloads.
    assert (
        client.post(BASE + "/community/media", headers=GUEST, content=_png_bytes()).status_code
        == 401
    )
    assert (
        client.post(
            BASE + "/community/media",
            headers=auth(alice),
            content=b"<svg onload=alert(1)></svg>",
        ).status_code
        == 422
    )
    assert (
        client.post(BASE + "/community/media", headers=auth(alice), content=b"").status_code == 422
    )
    assert (
        client.post(
            BASE + "/community/media",
            headers=auth(alice),
            content=b"\x89PNG\r\n\x1a\n" + b"0" * (10 * 1024 * 1024 + 1),
        ).status_code
        == 413
    )

    # EXIF transpose + EXIF stripping + resize to <=2048 full and <=480 thumb.
    uploaded = client.post(
        BASE + "/community/media",
        headers=auth(alice),
        content=_jpeg_with_exif(3000, 1500, orientation=6),
    )
    assert uploaded.status_code == 200, uploaded.text
    meta = uploaded.json()
    assert meta["mime_type"] == "image/webp"
    # Orientation 6 swaps 3000x1500 -> 1500x3000, then resized to long edge 2048 -> 1024x2048.
    assert meta["height"] == 2048 and meta["width"] == 1024
    media_id = meta["id"]

    # Draft media is readable only by uploader with private/no-store cache control.
    assert client.get(meta["thumb_url"]).status_code == 401
    assert client.get(meta["thumb_url"], headers=GUEST).status_code == 404
    assert client.get(meta["thumb_url"], headers=auth(bob)).status_code == 404
    owner_thumb = client.get(meta["thumb_url"], headers=auth(alice))
    assert owner_thumb.status_code == 200
    assert owner_thumb.headers["cache-control"] == "private, no-store"
    with Image.open(io.BytesIO(owner_thumb.content)) as thumb_img:
        assert thumb_img.format == "WEBP"
        assert max(thumb_img.size) == 480
        assert len(thumb_img.getexif()) == 0

    owner_full = client.get(meta["full_url"], headers=auth(alice))
    assert owner_full.status_code == 200
    with Image.open(io.BytesIO(owner_full.content)) as full_img:
        assert full_img.format == "WEBP"
        assert full_img.size == (1024, 2048)
        assert len(full_img.getexif()) == 0
        assert b"SecretCameraMake" not in owner_full.content

    # Animated GIF and PNG with alpha are supported.
    gif_res = client.post(
        BASE + "/community/media", headers=auth(alice), content=_animated_gif_bytes()
    )
    assert gif_res.status_code == 200, gif_res.text
    assert gif_res.json()["mime_type"] == "image/webp"

    # Bob cannot attach Alice's media via API or direct SQL RLS.
    game = "media-" + uuid4().hex
    bob_comment = "c" + uuid4().hex
    assert (
        _cmd(
            client,
            bob,
            action="publish",
            game_slug=game,
            comment_id=bob_comment,
            body="steal",
            media_ids=[media_id],
        ).status_code
        == 409
    )
    with pytest.raises(DBAPIError):
        with user_transaction(db.runtime, bob["user_id"], app_id="board_game_agent") as c:
            c.execute(
                comments.insert().values(
                    id=bob_comment,
                    user_id=bob["user_id"],
                    game_slug=game,
                    author_name="Bob",
                    body="sql-bypass",
                    media_count=1,
                )
            )
            c.execute(
                comment_media.insert().values(comment_id=bob_comment, media_id=media_id, position=0)
            )

    # Duplicate content shares storage blob; pruning Bob's orphan keeps Alice's file.
    same_png = _png_bytes(200, 100)
    a_dup = client.post(BASE + "/community/media", headers=auth(alice), content=same_png).json()
    b_dup = client.post(BASE + "/community/media", headers=auth(bob), content=same_png).json()
    orphan_only = client.post(
        BASE + "/community/media",
        headers=auth(bob),
        content=_png_bytes(80, 80, color=(99, 10, 10, 255)),
    ).json()

    # Alice attaches media_id and a_dup to a live comment.
    comment_id = "c" + uuid4().hex
    pub = _cmd(
        client,
        alice,
        action="publish",
        game_slug=game,
        comment_id=comment_id,
        body="",  # Pure photo comment allowed!
        rating=9,
        media_ids=[media_id, a_dup["id"]],
        is_spoiler=True,
    )
    assert pub.status_code == 200, pub.text

    # Now guests can read with mandatory revalidation + ETag 304.
    guest_read = client.get(meta["full_url"], headers=GUEST)
    assert guest_read.status_code == 200
    assert guest_read.headers["cache-control"] == "public, no-cache, must-revalidate"
    etag = guest_read.headers["etag"]
    assert client.get(meta["full_url"], headers={**GUEST, "If-None-Match": etag}).status_code == 304

    # Backdate Bob's two unattached uploads to >24h ago and run orphan cleanup.
    old_ts = datetime.now(UTC) - timedelta(hours=30)
    with db.migrator.begin() as c:
        c.execute(
            community_media.update()
            .where(community_media.c.id.in_([b_dup["id"], orphan_only["id"]]))
            .values(created_at=old_ts)
        )
    assert cleanup_orphan_media(db.runtime, media_dir) == 0
    removed_files = cleanup_orphan_media(db.runtime, media_dir, max_age_hours=24)
    assert removed_files == 2  # full + thumb of orphan_only, NOT a_dup's shared blob!
    assert client.get(a_dup["full_url"], headers=GUEST).status_code == 200
    assert client.get(b_dup["full_url"], headers=auth(bob)).status_code == 404
    assert client.get(orphan_only["full_url"], headers=auth(bob)).status_code == 404

    # Deleting Alice's comment revokes public & owner access to its attached images.
    assert (
        _cmd(client, alice, action="delete", game_slug=game, comment_id=comment_id).status_code
        == 200
    )
    assert client.get(meta["full_url"], headers=GUEST).status_code == 404
    assert client.get(meta["full_url"], headers=auth(alice)).status_code == 404
    assert cleanup_orphan_media(db.runtime, media_dir) == 4


def test_comments_v2_edit_rating_lock_votes_filters_and_nested_replies(media_env, db):
    client, _ = media_env
    alice, bob = login(client, "alice"), login(client, "bob")
    game = "v2-" + uuid4().hex

    # Upload 9 photos for Alice to attach to a single root comment + 2 photos for a reply.
    root_media = [
        client.post(
            BASE + "/community/media",
            headers=auth(alice),
            content=_png_bytes(60 + i, 50, color=(i * 20, 100, 150, 255)),
        ).json()["id"]
        for i in range(9)
    ]
    extra_media = client.post(
        BASE + "/community/media", headers=auth(alice), content=_png_bytes(40, 40)
    ).json()["id"]

    # 10 media IDs rejected by schema validation.
    assert (
        _cmd(
            client,
            alice,
            action="publish",
            game_slug=game,
            comment_id="c" + uuid4().hex,
            body="too many",
            media_ids=[*root_media, extra_media],
        ).status_code
        == 422
    )
    # Empty body with no media rejected.
    assert (
        _cmd(
            client,
            alice,
            action="publish",
            game_slug=game,
            comment_id="c" + uuid4().hex,
            body="   ",
        ).status_code
        == 422
    )

    c1 = "c" + uuid4().hex
    assert (
        _cmd(
            client,
            alice,
            action="publish",
            game_slug=game,
            comment_id=c1,
            body="九图长评",
            rating=9,
            media_ids=root_media,
            is_spoiler=True,
        ).status_code
        == 200
    )

    c2 = "c" + uuid4().hex
    assert (
        _cmd(
            client,
            bob,
            action="publish",
            game_slug=game,
            comment_id=c2,
            body="冷静吐槽二人变体偏单调",
            rating=5,
        ).status_code
        == 200
    )

    # Edit: Bob cannot edit Alice's comment; Alice cannot edit rating or media.
    assert (
        _cmd(client, bob, action="edit", game_slug=game, comment_id=c1, body="hack").status_code
        == 403
    )
    assert (
        _cmd(
            client, alice, action="edit", game_slug=game, comment_id=c1, body="改分", rating=10
        ).status_code
        == 422
    )
    assert (
        _cmd(
            client,
            alice,
            action="edit",
            game_slug=game,
            comment_id=c1,
            body="改图",
            media_ids=[extra_media],
        ).status_code
        == 422
    )
    edit_res = _cmd(
        client,
        alice,
        action="edit",
        game_slug=game,
        comment_id=c1,
        body="九图长评（补充修正）",
        is_spoiler=False,
    )
    assert edit_res.status_code == 200

    # Votes: mutually exclusive like/dislike; dislike count never exposed publicly.
    assert (
        _cmd(client, bob, action="vote", game_slug=game, comment_id=c1, vote=1).status_code == 200
    )
    assert (
        _cmd(client, alice, action="vote", game_slug=game, comment_id=c2, vote=-1).status_code
        == 200
    )
    feed_alice = client.get(BASE + "/community/comments/" + game, headers=auth(alice)).json()
    assert feed_alice["total_count"] == 2
    by_id = {item["id"]: item for item in feed_alice["comments"]}
    assert by_id[c1]["text"] == "九图长评（补充修正）"
    assert by_id[c1]["edited_at"] is not None
    assert by_id[c1]["rating"] == 9
    assert by_id[c1]["is_spoiler"] is False
    assert len(by_id[c1]["media"]) == 9
    assert by_id[c1]["likes"] == 1
    assert by_id[c2]["likes"] == 0
    assert by_id[c2]["my_vote"] == -1
    assert "dislikes" not in by_id[c2]
    assert "dislike_count" not in by_id[c2]

    # Bob switches c1 vote from like(1) to dislike(-1) -> likes drops to 0.
    assert (
        _cmd(client, bob, action="vote", game_slug=game, comment_id=c1, vote=-1).status_code == 200
    )
    feed_bob = client.get(BASE + "/community/comments/" + game, headers=auth(bob)).json()
    bob_c1 = next(item for item in feed_bob["comments"] if item["id"] == c1)
    assert bob_c1["likes"] == 0 and bob_c1["my_vote"] == -1
    feed_guest = client.get(BASE + "/community/comments/" + game, headers=GUEST).json()
    guest_c1 = next(item for item in feed_guest["comments"] if item["id"] == c1)
    assert guest_c1["likes"] == 0 and guest_c1["my_vote"] == 0

    # Filters: photos, high (8+), low (<=6), and explicit rating bucket 9-10.
    photos_only = client.get(
        BASE + "/community/comments/" + game, params={"filter": "photos"}, headers=GUEST
    ).json()
    assert [c["id"] for c in photos_only["comments"]] == [c1]
    high_only = client.get(
        BASE + "/community/comments/" + game, params={"filter": "high"}, headers=GUEST
    ).json()
    assert [c["id"] for c in high_only["comments"]] == [c1]
    low_only = client.get(
        BASE + "/community/comments/" + game, params={"filter": "low"}, headers=GUEST
    ).json()
    assert [c["id"] for c in low_only["comments"]] == [c2]
    bucket = client.get(
        BASE + "/community/comments/" + game,
        params={"rating_min": 9, "rating_max": 10},
        headers=GUEST,
    ).json()
    assert [c["id"] for c in bucket["comments"]] == [c1]
    assert (
        client.get(
            BASE + "/community/comments/" + game,
            params={"rating_min": 8, "rating_max": 4},
            headers=GUEST,
        ).status_code
        == 422
    )

    # Nested replies: support photos (pure-photo too), forbid rating, paginate chronologically.
    r1 = "c" + uuid4().hex
    reply_photo = client.post(
        BASE + "/community/media", headers=auth(bob), content=_png_bytes(70, 70)
    ).json()["id"]
    assert (
        _cmd(
            client,
            bob,
            action="publish",
            game_slug=game,
            comment_id="c" + uuid4().hex,
            body="bad rating reply",
            parent_id=c1,
            rating=8,
        ).status_code
        == 422
    )
    assert (
        _cmd(
            client,
            bob,
            action="publish",
            game_slug=game,
            comment_id=r1,
            body="",
            parent_id=c1,
            media_ids=[reply_photo],
        ).status_code
        == 200
    )
    r2 = "c" + uuid4().hex
    assert (
        _cmd(
            client,
            alice,
            action="publish",
            game_slug=game,
            comment_id=r2,
            body="回复 Bob 的晒图",
            parent_id=r1,
        ).status_code
        == 200
    )
    r3 = "c" + uuid4().hex
    assert (
        _cmd(
            client,
            bob,
            action="publish",
            game_slug=game,
            comment_id=r3,
            body="第三条楼中楼",
            parent_id=r2,
        ).status_code
        == 200
    )
    assert (
        _cmd(client, alice, action="vote", game_slug=game, comment_id=r1, vote=1).status_code == 200
    )

    # Root feed embeds reply_count=3 and first 2 preview_replies (with media & parent_author).
    root_view = client.get(BASE + "/community/comments/" + game, headers=auth(alice)).json()
    c1_view = next(item for item in root_view["comments"] if item["id"] == c1)
    assert c1_view["reply_count"] == 3
    assert [r["id"] for r in c1_view["preview_replies"]] == [r1, r2]
    assert len(c1_view["preview_replies"][0]["media"]) == 1
    assert c1_view["preview_replies"][0]["likes"] == 1
    assert c1_view["preview_replies"][0]["my_vote"] == 1
    assert c1_view["preview_replies"][1]["parent_author"] == bob["display_name"]

    # Replies endpoint paginates all 3 replies cleanly.
    page1 = client.get(
        f"{BASE}/community/comments/{game}/{c1}/replies", params={"limit": 2}, headers=auth(alice)
    ).json()
    assert page1["total_count"] == 3
    assert [r["id"] for r in page1["replies"]] == [r1, r2]
    assert page1["next_cursor"] is not None
    page2 = client.get(
        f"{BASE}/community/comments/{game}/{c1}/replies",
        params={"limit": 2, "cursor": page1["next_cursor"]},
        headers=auth(alice),
    ).json()
    assert [r["id"] for r in page2["replies"]] == [r3]
    assert page2["next_cursor"] is None
    assert page2["replies"][0]["parent_author"] == alice["display_name"]

    # Soft deleting c1 keeps skeleton because live replies exist, clears rating/body/media.
    assert _cmd(client, alice, action="delete", game_slug=game, comment_id=c1).status_code == 200
    after_del = client.get(BASE + "/community/comments/" + game, headers=GUEST).json()
    del_c1 = next(item for item in after_del["comments"] if item["id"] == c1)
    assert del_c1["deleted"] is True
    assert del_c1["text"] == ""
    assert del_c1["rating"] is None
    assert del_c1["media"] == []
    assert del_c1["reply_count"] == 3
    assert after_del["ratings"]["count"] == 1
    assert after_del["ratings"]["average"] == 5

    # Sorting: hot orders pinned -> likes DESC -> created_at DESC; latest ignores likes.
    c3 = "c" + uuid4().hex
    assert (
        _cmd(
            client, alice, action="publish", game_slug=game, comment_id=c3, body="新评论"
        ).status_code
        == 200
    )
    assert (
        _cmd(client, alice, action="vote", game_slug=game, comment_id=c2, vote=1).status_code == 200
    )
    hot_ids = [
        item["id"]
        for item in client.get(
            BASE + "/community/comments/" + game, params={"sort": "hot"}, headers=GUEST
        ).json()["comments"]
        if not item["deleted"]
    ]
    latest_ids = [
        item["id"]
        for item in client.get(
            BASE + "/community/comments/" + game, params={"sort": "latest"}, headers=GUEST
        ).json()["comments"]
        if not item["deleted"]
    ]
    assert hot_ids == [c2, c3]
    assert latest_ids == [c3, c2]

    # Pinned comment floats to top even in latest sort.
    with db.migrator.begin() as c:
        c.execute(comments.update().where(comments.c.id == c2).values(pinned_at=datetime.now(UTC)))
    pinned_latest = [
        item["id"]
        for item in client.get(
            BASE + "/community/comments/" + game, params={"sort": "latest"}, headers=GUEST
        ).json()["comments"]
        if not item["deleted"]
    ]
    assert pinned_latest == [c2, c3]

    # Filter-independent my_root_comment_id stays populated for signed-in authors even
    # when active filters exclude their own comment, and is None for guests.
    alice_photos = client.get(
        BASE + "/community/comments/" + game,
        params={"filter": "photos"},
        headers=auth(alice),
    )
    assert alice_photos.status_code == 200
    assert alice_photos.json()["comments"] == []
    assert alice_photos.json()["my_root_comment_id"] == c3
    guest_photos = client.get(
        BASE + "/community/comments/" + game,
        params={"filter": "photos"},
        headers=GUEST,
    )
    assert guest_photos.status_code == 200
    assert guest_photos.json()["my_root_comment_id"] is None


def test_withdraw_latest_rating_and_reject_stale_cursor(media_env):
    client, _ = media_env
    alice = login(client, "alice")
    game = "rating-history"
    url = BASE + "/community/comments/" + game
    for rating in (4, 9):
        cid = "c" + uuid4().hex
        assert (
            _cmd(
                client,
                alice,
                action="publish",
                game_slug=game,
                comment_id=cid,
                body="rating",
                rating=rating,
            ).status_code
            == 200
        )
    first = client.get(url, headers=GUEST, params={"limit": 1}).json()
    assert first["ratings"]["average"] == 9
    assert (
        _cmd(client, alice, action="vote", game_slug=game, comment_id=cid, vote=1).status_code
        == 200
    )
    stale = client.get(url, headers=GUEST, params={"cursor": first["next_cursor"]})
    assert stale.status_code == 409
    assert _cmd(client, alice, action="delete", game_slug=game, comment_id=cid).status_code == 200
    assert client.get(url, headers=GUEST).json()["ratings"]["count"] == 0


def test_interactions_directory_location_and_inbox(media_env, db):
    client, _ = media_env
    alice, bob = login(client, "alice"), login(client, "bob")
    base = BASE + "/community"
    directory = base + "/players"

    def players():
        result = client.get(directory, headers=auth(alice), params={"q": "雪"})
        assert result.status_code == 200, result.text
        return [p for p in result.json()["items"] if p["author_id"] == public_actor(bob["user_id"])]

    def inbox(user):
        with user_transaction(db.runtime, user["user_id"], app_id="board_game_agent") as c:
            return (
                c.exec_driver_sql("SELECT * FROM board_game_agent.community_notifications")
                .mappings()
                .all()
            )

    def alias(name):
        assert (
            client.post(directory + "/me", headers=auth(bob), json={"nickname": name}).status_code
            == 200
        )

    assert client.get(directory, headers=GUEST).status_code in (401, 403)
    alias("雪")
    (player,) = players()
    assert set(player) == {"nickname", "author_id"}
    mention = dict(player, start=2)
    game = "interactions"
    root = "c" + uuid4().hex
    reply = "c" + uuid4().hex

    def send(user, action, cid, **kwargs):
        res = _cmd(client, user, action=action, comment_id=cid, game_slug=game, **kwargs)
        assert res.status_code == 200, res.text

    send(bob, "publish", root, body="root")
    send(bob, "publish", "c" + uuid4().hex, parent_id=root, body="my own reply")
    send(bob, "vote", root, vote=1)
    assert not inbox(bob)
    send(alice, "vote", root, vote=1)
    (like_notice,) = inbox(bob)
    assert like_notice["kind"] == "like" and like_notice["excerpt"] == "root"
    send(alice, "vote", root, vote=0)
    assert not inbox(bob)
    send(alice, "publish", reply, parent_id=root, body="😀 @雪", mentions=[mention])
    assert not inbox(alice)
    (notice,) = inbox(bob)
    assert notice["kind"] == "reply" and notice["parent_excerpt"] == "root"

    def mark(user):
        return client.post(
            base + "/notifications/read", headers=auth(user), json={"ids": [str(notice["id"])]}
        ).json()["updated"]

    assert mark(alice) == 0 and mark(bob) == 1 and mark(bob) == 0
    send(alice, "edit", reply, body="😀 @雪 edited", mentions=[mention], is_spoiler=True)
    (updated,) = inbox(bob)
    assert updated["read_at"] and updated["excerpt"] == ""
    page = client.get(f"{base}/comments/{game}/locate/{reply}", headers=auth(bob)).json()
    assert page["root"]["author"] == "雪"
    assert page["root"]["id"] == root and page["replies"][0]["mentions"] == [mention]
    send(alice, "delete", reply)
    assert not inbox(bob)
    assert (
        client.get(f"{base}/comments/{game}/locate/{reply}", headers=auth(bob)).status_code == 404
    )
    other = "c" + uuid4().hex
    send(alice, "publish", other, body="original")
    send(alice, "edit", other, body="😀 @雪", mentions=[mention])
    assert inbox(bob)[0]["kind"] == "mention"
    send(alice, "edit", other, body="removed")
    assert not inbox(bob)
    # Retain unread items indefinitely, prune expired reads on the next delivery.
    send(alice, "publish", "c" + uuid4().hex, parent_id=root, body="past")
    with db.admin.begin() as c:
        c.execute(
            sa.text("""
          UPDATE board_game_agent.community_notifications SET read_at=now()-interval '91 days'
          WHERE recipient_user_id=:user
        """),
            {"user": bob["user_id"]},
        )
    send(alice, "publish", "c" + uuid4().hex, parent_id=root, body="new")
    assert [n["excerpt"] for n in inbox(bob)] == ["new"]
    alias("")
    assert not players()
    bad = _cmd(
        client,
        alice,
        action="edit",
        comment_id=other,
        game_slug=game,
        body="😀 @雪",
        mentions=[mention],
    )
    assert bad.status_code == 422


def test_legacy_comment_replay_preserves_original_receipt(media_env, db):
    import hashlib
    import json

    from app_data_service.modules.board_game_agent.models import receipts

    client, _ = media_env
    alice = login(client, "alice")
    for action, active in [("publish", False), ("delete", False), ("like", True), ("like", False)]:
        identifier = str(uuid4())
        old = dict(
            id=identifier,
            action=action,
            game_slug="splendor",
            comment_id="c" + uuid4().hex,
            body="old comment" if action == "publish" else "",
            rating=None,
            parent_id=None,
            active=active,
        )
        digest = hashlib.sha256(
            json.dumps(old, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        result = {"id": identifier, "status": "applied"}
        with user_transaction(db.runtime, alice["user_id"], app_id="board_game_agent") as c:
            c.execute(
                receipts.insert().values(
                    user_id=alice["user_id"], id=identifier, payload_hash=digest, result=result
                )
            )
        assert _cmd(client, alice, **old).json() == result
        assert _cmd(client, alice, **old, vote=1).status_code == 422
        old.pop("active")
        if action == "like":
            old.update(action="vote", vote=int(active))
        assert _cmd(client, alice, **old).json() == result
        for update in (
            {"body": "changed"},
            {"is_spoiler": True},
            {"media_ids": ["m" + uuid4().hex]},
            {"vote": -1},
            {"mentions": [dict(author_id="f" * 64, nickname="abc", start=0)]},
        ):
            conflict = _cmd(client, alice, **(old | update))
            assert conflict.status_code == 409
            assert conflict.json()["detail"] == "mutation_reused"


def test_decode_budgets_and_orientation(monkeypatch):
    from fastapi import HTTPException

    from app_data_service.modules.board_game_agent import community_media as media

    result = media.process_image(_jpeg_with_exif(4200, 2100))
    assert (result.width, result.height) == (1024, 2048)
    monkeypatch.setattr(media, "MAX_ANIMATED_PIXELS", 64 * 48)
    with pytest.raises(HTTPException) as error:
        media.process_image(_animated_gif_bytes())
    assert error.value.detail == "media_animation_too_large"
    monkeypatch.setattr(media, "MAX_IMAGE_PIXELS", 100)
    with pytest.raises(HTTPException) as error:
        media.process_image(_png_bytes())
    assert error.value.detail == "media_dimensions_too_large"


def test_vote_notifications_like_dislike_switch_cancel_and_privacy(db):
    gen = authenticated_fixture.__wrapped__(db)
    client, dsm_fixture, _, _ = next(gen)
    try:
        alice, bob = login(client, "alice"), login(client, "bob")
        dsm_fixture.seed += 10
        carol = login(client, "carol")
        assert len({alice["user_id"], bob["user_id"], carol["user_id"]}) == 3
        base = BASE + "/community"
        game = "vote-notices"
        root = "c" + uuid4().hex

        def inbox(user):
            with user_transaction(db.runtime, user["user_id"], app_id="board_game_agent") as c:
                return (
                    c.exec_driver_sql(
                        "SELECT * FROM board_game_agent.community_notifications "
                        "ORDER BY created_at DESC, id DESC"
                    )
                    .mappings()
                    .all()
                )

        def send(user, action, cid, **kwargs):
            res = _cmd(client, user, action=action, comment_id=cid, game_slug=game, **kwargs)
            assert res.status_code == 200, res.text

        assert (
            client.post(
                base + "/players/me", headers=auth(alice), json={"nickname": "阿歪"}
            ).status_code
            == 200
        )
        send(bob, "publish", root, body="两人局前期抢奇迹太上头了")

        # Self vote produces no notification.
        send(bob, "vote", root, vote=-1)
        assert not inbox(bob)

        # Dislike (middle finger) creates a recipient-only notification with nickname & excerpt.
        send(alice, "vote", root, vote=-1)
        assert not inbox(alice)
        assert not inbox(carol)
        (n1,) = inbox(bob)
        assert n1["kind"] == "dislike"
        assert n1["actor_name"] == "阿歪"
        assert n1["excerpt"] == "两人局前期抢奇迹太上头了"
        assert n1["read_at"] is None

        # Mark read; replaying the same vote does not reset read_at.
        assert (
            client.post(
                base + "/notifications/read", headers=auth(bob), json={"ids": [str(n1["id"])]}
            ).json()["updated"]
            == 1
        )
        send(alice, "vote", root, vote=-1)
        (still_read,) = inbox(bob)
        assert still_read["read_at"] is not None

        # Switching dislike -> like updates the same row in place and marks it unread again.
        send(alice, "vote", root, vote=1)
        (switched,) = inbox(bob)
        assert switched["id"] == n1["id"]
        assert switched["kind"] == "like"
        assert switched["read_at"] is None

        # Another user voting on the same comment creates a distinct row (no unique collision).
        send(carol, "vote", root, vote=-1)
        rows = inbox(bob)
        assert len(rows) == 2
        assert {r["kind"] for r in rows} == {"like", "dislike"}

        # Marking the target comment as spoiler clears excerpt across vote & reply notices.
        reply = "c" + uuid4().hex
        send(carol, "publish", reply, parent_id=root, body="确实上头")
        reply_notice = [r for r in inbox(bob) if r["kind"] == "reply"][0]
        assert reply_notice["parent_excerpt"] == "两人局前期抢奇迹太上头了"
        send(bob, "edit", root, body="剧透结局", is_spoiler=True)
        for row in inbox(bob):
            if row["comment_id"] == root:
                assert row["excerpt"] == ""
            elif row["comment_id"] == reply:
                assert row["parent_excerpt"] == ""

        # Cancelling vote deletes only that voter's notification.
        send(alice, "vote", root, vote=0)
        assert all(r["actor_name"] != "阿歪" for r in inbox(bob))

        # Deleting the comment removes its vote notices and clears child reply parent_excerpt.
        send(bob, "delete", root)
        assert all(r["comment_id"] != root for r in inbox(bob))
    finally:
        try:
            next(gen)
        except StopIteration:
            pass


def test_preferences_activity_read_watermarks_are_monotonic(media_env, db):
    client, _ = media_env
    alice = login(client, "alice")
    dataset_id = alice["dataset_id"]

    def upload_pref(record, changed_fields=None):
        mutation = {
            "id": str(uuid4()),
            "entity": "preferences",
            "record_id": "profile",
            "record": {"id": "profile", **record},
        }
        if changed_fields is not None:
            mutation["changed_fields"] = changed_fields
        res = client.post(
            BASE + "/sync/upload",
            headers=auth(alice),
            json={"dataset_id": dataset_id, "mutations": [mutation]},
        )
        assert res.status_code == 200, res.text
        return res.json()

    def read_pref():
        with user_transaction(db.runtime, alice["user_id"], app_id="board_game_agent") as c:
            return (
                c.exec_driver_sql(
                    "SELECT nickname, activity_read_catalog_revision, activity_read_at "
                    "FROM board_game_agent.preferences WHERE id = 'profile'"
                )
                .mappings()
                .one()
            )

    upload_pref(
        {
            "activity_read_catalog_revision": 32,
            "activity_read_at": "2026-12-29T10:00:00Z",
        },
        changed_fields=["activity_read_catalog_revision", "activity_read_at"],
    )
    row = read_pref()
    assert row["activity_read_catalog_revision"] == 32
    assert row["activity_read_at"].isoformat().startswith("2026-12-29T10:00:00")

    # Older offline device cannot regress either watermark.
    upload_pref(
        {
            "activity_read_catalog_revision": 28,
            "activity_read_at": "2026-12-28T09:00:00Z",
        },
        changed_fields=["activity_read_catalog_revision", "activity_read_at"],
    )
    row = read_pref()
    assert row["activity_read_catalog_revision"] == 32
    assert row["activity_read_at"].isoformat().startswith("2026-12-29T10:00:00")

    # Legacy full preference upload without watermark fields preserves server watermarks.
    upload_pref({"nickname": "Shane"})
    row = read_pref()
    assert row["nickname"] == "Shane"
    assert row["activity_read_catalog_revision"] == 32
    assert row["activity_read_at"].isoformat().startswith("2026-12-29T10:00:00")

    # Higher values advance cleanly.
    upload_pref(
        {
            "activity_read_catalog_revision": 35,
            "activity_read_at": "2026-12-29T14:30:00Z",
        },
        changed_fields=["activity_read_catalog_revision", "activity_read_at"],
    )
    row = read_pref()
    assert row["activity_read_catalog_revision"] == 35
    assert row["activity_read_at"].isoformat().startswith("2026-12-29T14:30:00")
