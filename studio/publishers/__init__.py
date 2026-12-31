"""Publishing direct channels at their scheduled time."""

from __future__ import annotations

import logging
from typing import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import channels as ch
from ..db import utcnow
from ..models import AppSetting, ChannelVersion, Post
from ..posts import finish_if_complete, is_publishable
from ..security import Actor, audit
from .bluesky import MaybePublished

log = logging.getLogger(__name__)
CHECK_FIRST = "This may already be posted. Look at the channel before you retry, or it could go out twice."
DEFAULT_RETRIES = 3  # how many more times to try a post that failed to publish (Settings can change it; 0 = never retry)
MAX_RETRIES = 10


def max_retries(db: Session) -> int:
    """Automatic retries after a failed publish, from Settings (default 3). 0 turns retrying off."""
    row = db.get(AppSetting, "publish.retries")
    try:
        value = int(row.value) if row is not None else DEFAULT_RETRIES
    except ValueError:
        value = DEFAULT_RETRIES
    return max(0, min(MAX_RETRIES, value))


def _bluesky(db):
    from .bluesky import BlueskyClient

    return BlueskyClient()


def _facebook(db):
    from .meta import FacebookClient

    return FacebookClient()


def _instagram(db):
    from .meta import InstagramClient

    return InstagramClient()


def _threads(db):
    from .meta import ThreadsClient, threads_token

    return ThreadsClient(token=threads_token(db))


def _website(db):
    from .website import WebsiteClient

    return WebsiteClient()


def _discord(db):
    from .discord import DiscordClient

    return DiscordClient()


def _linkedin(db):
    from .linkedin import LinkedInClient

    return LinkedInClient(db)


# Each factory takes the db session and returns a client whose publish(version)
# returns (public url, platform id).
PUBLISHERS: dict[str, Callable] = {
    "bluesky": _bluesky, "facebook": _facebook, "instagram": _instagram,
    "threads": _threads, "website": _website, "discord": _discord, "linkedin": _linkedin,
}


def due_versions(db: Session) -> list[ChannelVersion]:
    off = ch.disabled_keys(db)
    direct = [c.key for c in ch.CHANNELS.values() if c.key not in off and ch.mode(c) == "direct"]
    return db.scalars(
        select(ChannelVersion)
        .join(Post)
        .where(
            ChannelVersion.channel.in_(direct),
            ChannelVersion.enabled.is_(True),
            ChannelVersion.publish_state == "pending",
            ChannelVersion.scheduled_at <= utcnow(),
            Post.status == "approved",
        )
        .order_by(ChannelVersion.scheduled_at)
    ).all()


def publish_due(db: Session, factories: dict[str, Callable] | None = None) -> list[ChannelVersion]:
    """Publish every due direct version. Returns versions that just failed for good."""
    factories = factories or PUBLISHERS
    clients: dict[str, object] = {}
    failed: list[ChannelVersion] = []
    system = Actor.system()
    attempts_allowed = max_retries(db) + 1  # the first try plus the retries
    # Still "publishing" means the Studio stopped in the middle of an earlier pass, so nobody knows if it went out.
    for version in db.scalars(select(ChannelVersion).where(ChannelVersion.publish_state == "publishing")).all():
        _maybe_published(db, system, version, "The Studio stopped while posting this")
        failed.append(version)
        db.commit()
    for version in due_versions(db):
        # A pass can take minutes: someone may have withdrawn the post, or skipped the channel, since it began.
        db.refresh(version)
        db.refresh(version.post)
        if version.publish_state != "pending" or not version.enabled or version.post.status != "approved":
            continue
        ok, reason = is_publishable(version.post)
        if not ok:
            # Defense in depth: never send content that doesn't match its approval.
            version.publish_state = "failed"
            version.last_error = f"Blocked: {reason}"
            audit(db, system, "publish_blocked", "post", version.post_id, channel=version.channel, reason=reason)
            failed.append(version)
            db.commit()
            continue
        try:
            if version.channel not in clients:
                clients[version.channel] = factories[version.channel](db)
            if version.channel != "website":  # the website finds its own earlier pull request, so it can't post twice
                version.publish_state = "publishing"
                db.commit()
            url, external_id = clients[version.channel].publish(version)
        except MaybePublished as exc:
            log.warning("post %s may or may not be on %s: %s", version.post_id, version.channel, exc)
            clients.pop(version.channel, None)
            _maybe_published(db, system, version, str(exc))
            failed.append(version)
            db.commit()
            continue
        except Exception as exc:
            log.warning("publishing post %s to %s failed: %s", version.post_id, version.channel, exc)
            version.publish_state = "pending"
            version.attempts += 1
            version.last_error = str(exc)[:500]
            clients.pop(version.channel, None)
            if version.attempts >= attempts_allowed:
                version.publish_state = "failed"
                failed.append(version)
            audit(db, system, "publish_failed", "post", version.post_id, channel=version.channel,
                  error=version.last_error, attempt=version.attempts)
            db.commit()
            continue
        version.publish_state = "published"
        version.external_url = url
        version.external_id = external_id
        version.published_at = utcnow()
        version.last_error = ""
        audit(db, system, "published", "post", version.post_id, channel=version.channel, url=url)
        finish_if_complete(db, version.post)
        db.commit()
    return failed


def _maybe_published(db: Session, actor: Actor, version: ChannelVersion, why: str) -> None:
    version.publish_state = "failed"
    version.attempts += 1
    version.last_error = f"{why}. {CHECK_FIRST}"[:500]
    audit(db, actor, "publish_uncertain", "post", version.post_id, channel=version.channel, error=version.last_error)


def retry(db: Session, actor: Actor, version: ChannelVersion) -> None:
    version.publish_state = "pending"
    version.attempts = 0
    version.last_error = ""
    audit(db, actor, "publish_retry", "post", version.post_id, channel=version.channel)
