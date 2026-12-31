"""Email announcements: the monthly "Coming up at CGW" email and the occasional special one.

Rules (see the plan):
- Only classes, events and important organizational news. This is its own record type;
  nothing turns a social post into an email.
- 1-2 a month. A third in the same month needs an admin override, which is logged.
- Same approval rule as posts: a signed-in approver approves the exact content (hash),
  any edit clears the approval, and the sender re-checks it right before sending.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import re
import smtplib
import time
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import mailer
from .db import settings, utcnow
from .dolibarr import Dolibarr, valid_email
from .models import (
    Announcement,
    AnnouncementRecipient,
    AppSetting,
    Event,
    MediaAsset,
    Unsubscribe,
)
from .security import Actor, audit
from .timeutil import local_now, to_local

log = logging.getLogger(__name__)
MONTHLY_CAP = 2
DRAFT_DAYS_AHEAD = 12
EDITABLE = ("subject", "preheader", "intro", "closing", "items", "send_at")
DEFAULT_CLOSING = "Open Hack Night is every Thursday at 6 PM. It's free and open to everyone, no sign-up needed."

_env = Environment(loader=FileSystemLoader(str(Path(__file__).parent / "templates" / "email")),
                   autoescape=select_autoescape(["html"]))


class AnnouncementError(Exception):
    pass


# --- dates --------------------------------------------------------------------


def first_tuesday(year: int, month: int) -> date:
    d = date(year, month, 1)
    return d + timedelta(days=(1 - d.weekday()) % 7)


def monthly_send_at(year: int, month: int) -> datetime:
    from datetime import UTC
    from datetime import time as dtime

    local = datetime.combine(first_tuesday(year, month), dtime(settings().announce_hour), tzinfo=settings().timezone)
    return local.astimezone(UTC).replace(tzinfo=None)


def _month_bounds_utc(year: int, month: int) -> tuple[datetime, datetime]:
    from datetime import UTC
    from datetime import time as dtime

    tz = settings().timezone
    start = datetime.combine(date(year, month, 1), dtime(0), tzinfo=tz)
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    end = datetime.combine(nxt, dtime(0), tzinfo=tz)
    return start.astimezone(UTC).replace(tzinfo=None), end.astimezone(UTC).replace(tzinfo=None)


# --- creating drafts -----------------------------------------------------------


def event_item(event: Event) -> dict:
    from .calendar_sync import event_when, is_cancelled

    day, when = event_when(event)
    link = "" if is_cancelled(event) else (event.url or f"{settings().website_url}/calendar/")  # nothing to see for a cancelled event
    title = event.title
    if is_cancelled(event) and not title.strip().lower().startswith(("cancelled", "canceled")):
        title = f"Cancelled: {title}"
    return {"event_id": event.id, "title": title, "when": f"{day}, {when}", "where": event.location,
            "link": link, "blurb": ""}


def _dates(events: list[Event]) -> str:
    local = [to_local(e.start) for e in events]
    days = [str(d.day) for d in local]
    return f"{local[0]:%B} " + ", ".join(days[:-1]) + (" and " if len(days) > 1 else "") + days[-1]


def weekly_item(events: list[Event]) -> dict:
    """One line for a weekly event (Open Hack Night): "every Thursday" and the time, plus the dates in the
    month that are cancelled, if any. The regular dates aren't listed."""
    from .calendar_sync import event_when, is_cancelled

    running = [e for e in events if not is_cancelled(e)]
    off = [e for e in events if is_cancelled(e)]
    first = (running or off)[0]
    day, when = event_when(first)
    line = f"Every {day.split(',')[0]}, {when}"
    if off:
        line += f". Cancelled: {_dates(off)}"
    return {"event_id": first.id, "title": first.title, "when": line,
            "where": first.location, "link": first.url or f"{settings().website_url}/calendar/", "blurb": "",
            "weekly": True}


def add_to_calendar_url(event: Event) -> str:
    """A link that opens this one event in Google Calendar, ready to save (the site's own calendar page has no
    per-event address to link to). Times go in as UTC."""
    from urllib.parse import urlencode

    if event.all_day:
        first, last = event.start.date(), (event.end or event.start + timedelta(days=1)).date()
        dates = f"{first:%Y%m%d}/{max(last, first + timedelta(days=1)):%Y%m%d}"
    else:
        dates = f"{event.start:%Y%m%dT%H%M%SZ}/{(event.end or event.start + timedelta(hours=2)):%Y%m%dT%H%M%SZ}"
    query = {"action": "TEMPLATE", "text": event.title, "dates": dates, "location": event.location,
             "details": f"{settings().website_url}/calendar/"}
    return "https://calendar.google.com/calendar/render?" + urlencode(query)


def month_items(db: Session, send_at: datetime, month_end: datetime) -> list[dict]:
    """What goes in a month's newsletter: each one-off event in that month (cancelled ones too, marked as such),
    and each weekly event as a single line. Nothing outside the month."""
    events = db.scalars(
        select(Event).where(Event.start >= send_at, Event.start < month_end, Event.status.in_(("active", "cancelled")),
                            Event.recurring.is_(False), Event.email_ok.is_(True)).order_by(Event.start)
    ).all()
    from .calendar_sync import is_cancelled

    # Days a weekly series already lists as cancelled, and start times that still have a live event.
    series_off = {(to_local(x.start).date()) for x in events if x.series and is_cancelled(x)}
    live_starts = {x.start for x in events if not is_cancelled(x)}
    keyed, seen = [], set()
    for e in events:
        if e.series:
            if e.series in seen:
                continue
            seen.add(e.series)
            keyed.append((e.start, weekly_item([x for x in events if x.series == e.series])))
        elif is_cancelled(e) and (to_local(e.start).date() in series_off or e.start in live_starts):
            continue  # already named in a weekly line, or replaced by another event at the same time
        else:
            keyed.append((e.start, event_item(e)))
    return [item for _, item in sorted(keyed, key=lambda k: k[0])]  # in date order


def emailed_media(db: Session, exclude_id: int | None = None) -> dict[int, str]:
    """Photos already used in another email (sent, or still waiting), as {media id: that email's subject}.
    A photo goes in one email only."""
    out: dict[int, str] = {}
    for other in db.scalars(select(Announcement).where(Announcement.status != "cancelled")).all():
        if other.id == exclude_id:
            continue
        for _, media_id in PHOTO_RE.findall(f"{other.intro}\n{other.closing}"):
            out.setdefault(int(media_id), other.subject)
    return out


def member_projects(db: Session, limit: int = 2, days: int = 60, exclude_id: int | None = None) -> list[dict]:
    """The latest member-project posts that actually went out on social media, newest first, for the monthly
    email's closing. Photos come first (a video can't sit in an email); each has the caption that was posted."""
    from .models import ChannelVersion, Post

    since = utcnow() - timedelta(days=days)
    rows = db.execute(
        select(ChannelVersion, Post).join(Post).where(
            Post.pillar == "member_projects", ChannelVersion.publish_state == "published",
            ChannelVersion.published_at >= since).order_by(ChannelVersion.published_at.desc())
    ).all()
    used = emailed_media(db, exclude_id)
    out, seen = [], set()
    for version, post in rows:
        if post.id in seen:
            continue
        seen.add(post.id)
        photo = next((m for m in post.media if m.kind == "image" and not {"event-card", "event-badge"} & set(m.tags or [])
                      and m.id not in used), None)
        if any(m.id in used for m in post.media):
            continue  # this project already went out in an earlier email
        out.append({"post_id": post.id, "title": post.display_title, "posted_on": version.channel,
                    "caption": version.body.strip(), "photo_media_id": photo.id if photo else None,
                    "photo_description": photo.description if photo else "",
                    "credit": next((m.credit for m in post.media if m.credit), "")})
    out.sort(key=lambda p: p["photo_media_id"] is None)
    return out[:limit]


def refresh_items(db: Session, actor: Actor, ann: Announcement) -> list[dict]:
    """Rebuild a monthly draft's list from the calendar (for example after the list was built an older way),
    keeping the descriptions already written for lines that are still there."""
    if ann.kind != "monthly" or ann.status not in ("needs_claude", "draft", "in_review"):
        raise AnnouncementError("Only a monthly email that isn't approved yet can be rebuilt from the calendar.")
    year, month = (int(x) for x in ann.month.split("-"))
    _, month_end = _month_bounds_utc(year, month)
    old = ann.items
    items = month_items(db, ann.send_at, month_end)
    for item in items:
        same = next((o for o in old if o.get("event_id") == item["event_id"] and o.get("blurb")), None) \
            or next((o for o in old if o.get("title") == item["title"] and o.get("blurb")), None)
        if same:
            item["blurb"] = same["blurb"]
    update(db, actor, ann, items=items)
    audit(db, actor, "items_refreshed", "announcement", ann.id, items=len(items))
    return items


def ensure_monthly(db: Session, early: bool = False) -> Announcement | None:
    """Create next month's draft about 12 days before its send date (the first Tuesday). With early=True the
    12-day wait is skipped: the next newsletter that hasn't been started yet is created now."""
    now = utcnow()
    today = local_now().date()
    for year, month in ((today.year, today.month), (today.year + (today.month == 12), today.month % 12 + 1)):
        key = f"{year:04d}-{month:02d}"
        send_at = monthly_send_at(year, month)
        if send_at <= now or (not early and send_at - now > timedelta(days=DRAFT_DAYS_AHEAD)):
            continue
        if db.scalar(select(Announcement).where(Announcement.kind == "monthly", Announcement.month == key)):
            continue
        _, month_end = _month_bounds_utc(year, month)
        items = month_items(db, send_at, month_end)
        name = date(year, month, 1).strftime("%B")
        ann = Announcement(kind="monthly", month=key, subject=f"Coming up at CGW: {name}",
                           items=items, closing=DEFAULT_CLOSING, send_at=send_at,
                           status="needs_claude")
        db.add(ann)
        db.flush()
        audit(db, Actor.system(), "announcement_created", "announcement", ann.id, month=key, items=len(items))
        return ann
    return None


def create_special(db: Session, actor: Actor, subject: str, send_at: datetime) -> Announcement:
    if not actor.is_human or not actor.user.has_role("editor"):
        raise AnnouncementError("Only editors can start a special announcement.")
    ann = Announcement(kind="special", subject=subject.strip()[:200], send_at=send_at, items=[], status="draft",
                       closing=DEFAULT_CLOSING)
    db.add(ann)
    db.flush()
    audit(db, actor, "announcement_created", "announcement", ann.id, kind="special")
    return ann


# --- approval ------------------------------------------------------------------


def content_hash(ann: Announcement) -> str:
    payload = {"id": ann.id, **{k: getattr(ann, k) for k in ("subject", "preheader", "intro", "closing", "items")},
               "send_at": ann.send_at.isoformat() if ann.send_at else None}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def same_month_count(db: Session, ann: Announcement) -> int:
    if ann.send_at is None:
        return 0
    local = to_local(ann.send_at)
    start, end = _month_bounds_utc(local.year, local.month)
    return len(db.scalars(select(Announcement.id).where(
        Announcement.id != ann.id, Announcement.status.in_(("approved", "sent")),
        Announcement.send_at >= start, Announcement.send_at < end)).all())


MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
               "October", "November", "December"]


def other_month_mentions(ann: Announcement) -> list[str]:
    """The monthly email covers its own month only: flag the text if it names another month."""
    own = MONTH_NAMES[int(ann.month.split("-")[1]) - 1]
    text = f"{ann.subject}\n{ann.preheader}\n{ann.intro}\n{ann.closing}"
    found = []
    for name in MONTH_NAMES:
        pattern = r"\bMay\b(?= \d)" if name == "May" else rf"\b{name}\b"
        if name != own and re.search(pattern, text):
            found.append(f"it mentions {name}, but this email is only about {own}")
    return found


def problems(db: Session, ann: Announcement) -> list[str]:
    found = []
    if not ann.subject.strip():
        found.append("the subject is empty")
    if not ann.intro.strip():
        found.append("the opening paragraph is empty")
    for _, media_id in PHOTO_RE.findall(f"{ann.intro}\n{ann.closing}"):
        asset = db.get(MediaAsset, int(media_id))
        if asset is None or asset.kind != "image":
            found.append(f"photo {media_id} isn't a photo in the library")
    used = emailed_media(db, ann.id)
    for _, media_id in PHOTO_RE.findall(f"{ann.intro}\n{ann.closing}"):
        if int(media_id) in used:
            found.append(f"photo {media_id} was already in the email \"{used[int(media_id)]}\"; use a different one")
    if ann.kind == "monthly" and ann.month:
        found += other_month_mentions(ann)
    if ann.kind == "monthly" and not ann.items:
        found.append("there are no classes or events in it; cancel it or add news to the opening")
    if any(not str(i.get("blurb", "")).strip() for i in ann.items):
        found.append("some items have no description")
    if ann.send_at is None:
        found.append("no send time")
    elif ann.send_at < utcnow() - timedelta(minutes=5) and ann.status != "sent":
        found.append("the send time is in the past")
    if same_month_count(db, ann) >= MONTHLY_CAP and not ann.override_cap:
        found.append(f"this would be email number {MONTHLY_CAP + 1} this month; the limit is {MONTHLY_CAP} "
                     "unless an admin overrides it")
    return found


def is_sendable(ann: Announcement) -> tuple[bool, str]:
    if ann.status != "approved":
        return False, f"status is {ann.status}"
    if not ann.approved_hash or not ann.approved_by_id:
        return False, "no recorded approval"
    if content_hash(ann) != ann.approved_hash:
        return False, "changed after it was approved"
    return True, ""


def update(db: Session, actor: Actor, ann: Announcement, **fields) -> list[str]:
    if ann.status in ("sent", "cancelled"):
        raise AnnouncementError("This email was already sent or cancelled.")
    if actor.type == "mcp" and ann.status == "approved":
        raise AnnouncementError("Approved emails can only be edited in the web app.")
    changed = []
    for key, value in fields.items():
        if key in EDITABLE and value is not None and getattr(ann, key) != value:
            setattr(ann, key, value)
            changed.append(key)
    if not changed:
        return changed
    ann.updated_at = utcnow()
    if ann.status == "approved":
        ann.status = "in_review"
        ann.approved_hash = ann.approved_by_id = ann.approved_at = None
        audit(db, actor, "approval_cleared", "announcement", ann.id, fields=changed)
    elif ann.status == "needs_claude":
        ann.status = "draft"
    audit(db, actor, "announcement_edited", "announcement", ann.id, fields=changed)
    return changed


def submit(db: Session, actor: Actor, ann: Announcement) -> None:
    if ann.status not in ("needs_claude", "draft"):
        raise AnnouncementError(f"An email that is {ann.status.replace('_', ' ')} can't be submitted.")
    found = problems(db, ann)
    if found:
        raise AnnouncementError("Can't send for review yet: " + "; ".join(found) + ".")
    ann.status = "in_review"
    ann.review_comment = ""
    audit(db, actor, "submitted", "announcement", ann.id)


def approve(db: Session, actor: Actor, ann: Announcement, seen_hash: str | None) -> None:
    if not actor.is_human or not actor.user.has_role("approver"):
        raise AnnouncementError("Only a signed-in approver can approve emails.")
    if ann.status != "in_review":
        raise AnnouncementError("Only emails in review can be approved.")
    found = problems(db, ann)
    if found:
        raise AnnouncementError("Can't approve yet: " + "; ".join(found) + ".")
    current = content_hash(ann)
    if seen_hash != current:
        raise AnnouncementError("This email changed after you opened it. Review the new version and approve again.")
    if tested_version(db, ann) is None:
        raise AnnouncementError("Send yourself a test of this exact version first (Send a test to me), check how it "
                                "looks, then approve. Any edit means testing again.")
    ann.approved_hash, ann.approved_by_id, ann.approved_at, ann.status = current, actor.user.id, utcnow(), "approved"
    audit(db, actor, "approved", "announcement", ann.id, hash=current, send_at=ann.send_at.isoformat())


def send_back(db: Session, actor: Actor, ann: Announcement, comment: str, cancel: bool = False) -> None:
    if not actor.is_human or not actor.user.has_role("approver"):
        raise AnnouncementError("Only an approver can do that.")
    if ann.status in ("sent", "cancelled"):
        raise AnnouncementError("This email was already sent or cancelled.")
    ann.status = "cancelled" if cancel else "draft"
    ann.review_comment = comment
    ann.approved_hash = ann.approved_by_id = ann.approved_at = None
    audit(db, actor, "cancelled" if cancel else "changes_requested", "announcement", ann.id, comment=comment)


def set_override(db: Session, actor: Actor, ann: Announcement, on: bool) -> None:
    if not actor.is_human or not actor.user.has_role("admin"):
        raise AnnouncementError("Only an admin can override the monthly limit.")
    ann.override_cap = on
    audit(db, actor, "cap_override", "announcement", ann.id, on=on)


# --- rendering -------------------------------------------------------------------


def _inline(text: str) -> str:
    """Escape, then allow **bold** and [links](https://...) only."""
    out = html.escape(text)
    out = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", out)
    return re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
                  r'<a href="\2" style="color:#983c1e">\1</a>', out)


PHOTO_RE = re.compile(r"!\[([^\]]*)\]\(photo:(\d+)\)")


def _photo(alt: str, media_id: str) -> str:
    from . import public_media

    return (f'<img src="{public_media.url_for(int(media_id), "jpg")}" alt="{html.escape(alt, quote=True)}" width="544" '
            'style="display:block;width:100%;max-width:544px;height:auto;border-radius:6px;border:0">')


def paragraphs(text: str) -> list[str]:
    """Paragraphs as HTML. A paragraph that is only ![what's in it](photo:ID) becomes the library photo."""
    out = []
    for p in (text or "").split("\n\n"):
        p = p.strip()
        if not p:
            continue
        one = PHOTO_RE.fullmatch(p)
        if one:
            out.append(_photo(one.group(1), one.group(2)))
        elif p.startswith("## "):
            out.append(f'<span style="display:block;font-size:19px;font-weight:bold;line-height:1.3;color:#1f1f23">'
                       f'{_inline(p[3:].strip())}</span>')
        else:
            out.append(_inline(p).replace("\n", "<br>"))
    return out


def plain(text: str) -> str:
    text = PHOTO_RE.sub(lambda m: f"[Photo: {m.group(1)}]" if m.group(1) else "", text or "")
    text = re.sub(r"^## ", "", text, flags=re.MULTILINE)
    return re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"\1 (\2)", (text or "").replace("**", ""))


SOCIAL_SITES = [("facebook", "Facebook"), ("instagram", "Instagram"), ("bluesky", "Bluesky"), ("threads", "Threads"),
                ("youtube", "YouTube"), ("tiktok", "TikTok"), ("linkedin", "LinkedIn"), ("discord", "Discord")]


def social_links(ann: Announcement) -> list[dict]:
    """The "Follow us" links for the email footer: only the ones set on the Settings > Emails page."""
    from sqlalchemy.orm import object_session

    db = object_session(ann)
    if db is None:
        return []
    out = []
    for key, label in SOCIAL_SITES:
        row = db.get(AppSetting, f"social.{key}")
        if row is not None and row.value.strip():
            out.append({"key": key, "label": label, "url": row.value.strip()})
    return out


def _item_calendar(ann: Announcement, item: dict) -> str:
    """The "Add to calendar" link for a one-off event line (not weekly lines or cancelled events)."""
    from sqlalchemy.orm import object_session

    from .calendar_sync import is_cancelled

    db = object_session(ann)
    event = db.get(Event, item["event_id"]) if db is not None and item.get("event_id") and not item.get("weekly") else None
    return add_to_calendar_url(event) if event is not None and not is_cancelled(event) else ""


def render(ann: Announcement, unsubscribe_url: str) -> tuple[str, str]:
    ctx = {"a": ann, "intro": paragraphs(ann.intro), "closing": paragraphs(ann.closing),
           "items": [{**i, "blurb_html": _inline(i.get("blurb", "")), "calendar_url": _item_calendar(ann, i)}
                     for i in ann.items],
           "icon_base": settings().media_base_url,
           "unsubscribe_url": unsubscribe_url, "address": settings().org_address,
           "site": settings().website_url, "plain": plain, "socials": social_links(ann)}
    return _env.get_template("announcement.html").render(ctx), _env.get_template("announcement.txt").render(ctx)


# --- unsubscribe -----------------------------------------------------------------


def _sig(email: str) -> str:
    return hmac.new(settings().secret_key.encode(), f"unsub:{email.lower()}".encode(), hashlib.sha256).hexdigest()[:24]


def unsubscribe_token(email: str) -> str:
    return base64.urlsafe_b64encode(email.lower().encode()).decode().rstrip("=") + "." + _sig(email)


def email_from_token(token: str) -> str | None:
    try:
        encoded, sig = token.rsplit(".", 1)
        email = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode()
    except (ValueError, UnicodeDecodeError):
        return None
    return email if valid_email(email) and hmac.compare_digest(sig, _sig(email)) else None


def unsubscribe_url(email: str) -> str:
    return f"{settings().media_base_url}/u/{unsubscribe_token(email)}"


def record_unsubscribe(db: Session, email: str, dolibarr: Dolibarr | None = None) -> Unsubscribe:
    row = Unsubscribe(email=email.lower())
    db.add(row)
    db.flush()
    audit(db, Actor.system(), "unsubscribed", "unsubscribe", row.id)
    sync_unsubscribe(row, dolibarr)
    return row


def sync_unsubscribe(row: Unsubscribe, dolibarr: Dolibarr | None = None) -> None:
    if not settings().dolibarr_configured:
        row.error = "Dolibarr isn't configured; kept locally"
        return
    try:
        (dolibarr or Dolibarr()).unsubscribe(row.email)
        row.synced_at, row.error = utcnow(), ""
    except Exception as exc:
        row.error = str(exc)[:300]


def sync_pending_unsubscribes(db: Session, dolibarr: Dolibarr | None = None) -> int:
    rows = db.scalars(select(Unsubscribe).where(Unsubscribe.synced_at.is_(None))).all()
    for row in rows:
        sync_unsubscribe(row, dolibarr)
    return len(rows)


# --- sending ------------------------------------------------------------------------


def _saved(ann: Announcement, key: str) -> str:
    """A sender choice made on the Settings > Emails page, if there is one."""
    from sqlalchemy.orm import object_session

    db = object_session(ann)
    row = db.get(AppSetting, key) if db is not None else None
    return row.value.strip() if row is not None else ""


def sender_address(ann: Announcement) -> str:
    """The monthly newsletter comes from the info address; a one-off (event or news) announcement from the
    events address. Replies go to the same address. Settings > Emails overrides the environment."""
    s = settings()
    if ann.kind == "monthly":
        return _saved(ann, "sender.newsletter") or s.newsletter_address
    return _saved(ann, "sender.events") or s.events_address


def sender_name(ann: Announcement) -> str:
    return _saved(ann, "sender.name") or settings().announce_name


def build_message(ann: Announcement, to: str, test: bool = False) -> EmailMessage:
    address = sender_address(ann)
    unsub = unsubscribe_url(to)
    html_body, text_body = render(ann, unsub)
    msg = EmailMessage()
    msg["From"] = formataddr((sender_name(ann), address))
    msg["To"] = to
    msg["Reply-To"] = address
    # Each test has its own subject: mail apps (Gmail) fold same-subject messages into one thread and hide the
    # repeated footer behind a "..." button, which makes a test look broken.
    msg["Subject"] = (f"[TEST {local_now():%I:%M:%S %p}] " if test else "") + ann.subject
    msg["Message-ID"] = make_msgid(domain=address.split("@")[-1] or None)
    msg["List-Unsubscribe"] = f"<{unsub}>"
    msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"  # RFC 8058 one-click
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    return msg


class _Transport:
    """One SMTP connection for a whole send (or the in-memory outbox in tests)."""

    def __enter__(self):
        self.connect()
        return self

    def connect(self) -> None:
        s = settings()
        self.smtp = None
        if s.mail_backend == "smtp":
            self.smtp = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=30)
            if s.smtp_starttls:
                self.smtp.starttls()
            if s.smtp_user:
                self.smtp.login(s.smtp_user, s.smtp_password)

    def send(self, msg: EmailMessage) -> None:
        if self.smtp is not None:
            self.smtp.send_message(msg)
        elif settings().mail_backend == "memory":
            mailer.outbox.append(msg)
        else:
            log.info("EMAIL to %s: %s", msg["To"], msg["Subject"])

    def __exit__(self, *exc):
        if self.smtp is not None:
            try:
                self.smtp.quit()
            except (smtplib.SMTPException, OSError):
                pass  # the connection is gone already; what was sent is sent


def send_test(ann: Announcement, to: str, db: Session | None = None) -> None:
    """Send the email to one address, marked [TEST]. With a session, remember that this exact version was
    tested: approving needs that (see approve)."""
    with _Transport() as t:
        t.send(build_message(ann, to, test=True))
    if db is not None:
        record_test(db, ann, to)


def record_test(db: Session, ann: Announcement, to: str) -> None:
    value = f"{content_hash(ann)}|{to}|{utcnow().isoformat(timespec='minutes')}"
    row = db.get(AppSetting, f"ann_test.{ann.id}")
    if row is None:
        db.add(AppSetting(key=f"ann_test.{ann.id}", value=value))
    else:
        row.value = value
    db.flush()


def tested_version(db: Session, ann: Announcement) -> dict | None:
    """The test send of this exact version (same content and send time), or None if it hasn't been tested
    since the last edit."""
    row = db.get(AppSetting, f"ann_test.{ann.id}")
    if row is None:
        return None
    digest, _, rest = row.value.partition("|")
    to, _, when = rest.partition("|")
    return {"to": to, "at": when} if digest == content_hash(ann) else None


def recipients(db: Session, dolibarr: Dolibarr | None = None) -> list[dict]:
    pending = {u.email for u in db.scalars(select(Unsubscribe).where(Unsubscribe.synced_at.is_(None)))}
    return [r for r in (dolibarr or Dolibarr()).recipients() if r["email"].lower() not in pending]


class ConnectionLost(AnnouncementError):
    """The mail server went away in the middle of a send."""


def _connection_lost(exc: OSError) -> bool:
    """Not a reply about one address (those are SMTPExceptions too), but the connection itself."""
    return isinstance(exc, (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError)) or not isinstance(exc, smtplib.SMTPException)


def send(db: Session, ann: Announcement, dolibarr: Dolibarr | None = None, pause: float = 0.2) -> int:
    """Send to the list. Safe to resume: addresses already sent to are skipped, and failed ones are tried again.
    After a lost connection it connects again; if that doesn't help, it stops and leaves the email approved, so
    the next pass carries on from there."""
    ok, reason = is_sendable(ann)
    if not ok:
        raise AnnouncementError(f"Not sending: {reason}.")
    dol = dolibarr or Dolibarr()
    known = {r.email.lower(): r for r in db.scalars(
        select(AnnouncementRecipient).where(AnnouncementRecipient.announcement_id == ann.id))}
    sent = 0
    with _Transport() as t:
        for r in recipients(db, dol):
            row = known.get(r["email"].lower())
            if row is not None and row.status == "sent":
                continue
            if row is None:
                row = AnnouncementRecipient(announcement_id=ann.id, email=r["email"], contact_id=r["contact_id"])
                known[r["email"].lower()] = row
            try:
                message = build_message(ann, r["email"])
                try:
                    t.send(message)
                except OSError as exc:
                    if not _connection_lost(exc):
                        raise
                    log.warning("announcement %s: mail server connection lost (%s); connecting again", ann.id, exc)
                    try:
                        t.connect()
                        t.send(message)
                    except OSError as again:
                        if not _connection_lost(again):
                            raise
                        raise ConnectionLost(f"The mail server connection was lost after {sent} emails ({again}). "
                                             "The rest go out on the next try.") from again
                row.status, row.error, row.sent_at = "sent", "", utcnow()
                sent += 1
            except ConnectionLost:
                raise
            except Exception as exc:
                row.status, row.error = "failed", str(exc)[:300]
            db.add(row)
            db.commit()
            if pause:
                time.sleep(pause)
    rows = db.scalars(select(AnnouncementRecipient).where(AnnouncementRecipient.announcement_id == ann.id)).all()
    ann.status, ann.sent_at = "sent", utcnow()
    ann.recipient_count = sum(1 for r in rows if r.status == "sent")
    audit(db, Actor.system(), "announcement_sent", "announcement", ann.id, sent=ann.recipient_count,
          failed=sum(1 for r in rows if r.status == "failed"))
    db.commit()
    for r in rows:  # Dolibarr keeps the email history; best effort
        if r.status == "sent" and r.contact_id:
            try:
                dol.log_email(r.contact_id, ann.subject, f"CGW Content Studio announcement {ann.id}")
            except Exception as exc:
                log.warning("logging email to Dolibarr contact %s failed: %s", r.contact_id, exc)
    return sent


def due(db: Session) -> list[Announcement]:
    return db.scalars(select(Announcement).where(Announcement.status == "approved",
                                                 Announcement.send_at <= utcnow())).all()
