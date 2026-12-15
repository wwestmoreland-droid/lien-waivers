"""Inbound email: poll mailboxes, keep waiver-related mail, match it, file attachments.

Matching order: Gmail thread -> [LW-123] token in the subject -> sender + project.
Anything unmatched lands in the Unmatched inbox. Read-only mailboxes are never changed.
"""
from __future__ import annotations

from dataclasses import dataclass

import re
from datetime import date, datetime, timezone
from pathlib import Path

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import (
    EmailAttachment,
    EmailEvent,
    EmailMessage,
    Mailbox,
    Project,
    ReviewItem,
    Subcontract,
    Vendor,
    Waiver,
)
from app.mail import mailboxes, outbound
from app.mail.provider import CursorExpired, Incoming, MessageGone, TokenError
from app.services import filestore
from app.services.reviews import upsert_review
from app.smartsheet.sync import PUBLIC_MAIL_DOMAINS
from app.waivers.types import WaiverStatus, WaiverType

log = structlog.get_logger()

TOKEN_RE = re.compile(r"\[(LW|SD)-(\d+)\]", re.I)
WAIVER_WORDS = re.compile(r"lien|waiver|release", re.I)
AUTO_REPLY_SUBJECT = re.compile(r"^(automatic reply|auto[- ]?reply|out of (the )?office|ooo\b|away from)", re.I)
BOUNCE_FROM = re.compile(r"mailer-daemon|postmaster", re.I)
BOUNCE_SUBJECT = re.compile(r"delivery status notification|undeliverable|delivery has failed|returned mail|"
                            r"failure notice|could not be delivered", re.I)
INTERNAL_DOMAIN = "buildoutpros.com"


def now() -> datetime:
    return datetime.now(timezone.utc)


def _domain(addr: str) -> str:
    return addr.rsplit("@", 1)[-1].lower() if "@" in addr else ""


def is_auto_reply(msg: Incoming) -> bool:
    h = msg.headers
    if h.get("auto-submitted", "no").lower() not in ("no", ""):
        return True
    if h.get("x-autoreply") or h.get("x-autorespond") or "auto_reply" in h.get("x-auto-response-suppress", "").lower():
        return True
    return bool(AUTO_REPLY_SUBJECT.search(msg.subject or ""))


def is_bounce(msg: Incoming) -> bool:
    return bool(BOUNCE_FROM.search(msg.from_addr)) or bool(BOUNCE_SUBJECT.search(msg.subject or ""))


def looks_like_waiver_file(name: str) -> bool:
    return name.lower().endswith((".pdf", ".jpg", ".jpeg", ".png", ".heic", ".tif", ".tiff"))


# ---------------------------------------------------------------- vendor lookup

def vendor_for_address(db: Session, addr: str) -> Vendor | None:
    """Exact known address first, then a company domain known for the vendor. Our own people
    are never a vendor, even when Smartsheet lists them in a sub's PM column."""
    addr = addr.lower()
    if _domain(addr) == INTERNAL_DOMAIN:
        return None
    from sqlalchemy import or_
    sc = db.scalar(select(Subcontract).where(or_(
        Subcontract.billing_email == addr, Subcontract.pm_email == addr,
        Subcontract.estimator_email == addr, Subcontract.foreman_email == addr)))
    if sc:
        return sc.vendor
    v = db.scalar(select(Vendor).where(or_(Vendor.billing_email == addr, Vendor.waiver_email == addr)))
    if v:
        return v
    from app.db.models import Contact
    c = db.scalar(select(Contact).where(Contact.email == addr, Contact.status == "confirmed",
                                        Contact.vendor_id.is_not(None)))
    if c is not None:
        return c.vendor  # e.g. a bookkeeper on Gmail you confirmed for the sub
    dom = _domain(addr)
    if not dom or dom in PUBLIC_MAIL_DOMAINS or dom == INTERNAL_DOMAIN:
        return None
    for v in db.scalars(select(Vendor).where(Vendor.email_domains.is_not(None))):
        if dom in (v.email_domains or []):
            return v
    return None


def open_waivers_for_vendor(db: Session, vendor_id: int) -> list[Waiver]:
    return list(db.scalars(
        select(Waiver).join(Subcontract).join(Project)
        .where(Subcontract.vendor_id == vendor_id, Project.is_tracked.is_(True), Waiver.supplier_id.is_(None),
               Waiver.status.in_((WaiverStatus.SENT.value, WaiverStatus.REJECTED.value)))))


def unsent_waivers_for_vendor(db: Session, vendor_id: int) -> list[Waiver]:
    """The sub's waivers we haven't sent yet (in Ready to send, or held for the monthly send)."""
    return list(db.scalars(
        select(Waiver).join(Subcontract).join(Project)
        .where(Subcontract.vendor_id == vendor_id, Project.is_tracked.is_(True), Waiver.supplier_id.is_(None),
               Waiver.status.in_((WaiverStatus.DRAFT.value, WaiverStatus.NEEDS_REVIEW.value)))))


def newest_unsent(db: Session, vendor_id: int, text: str = "") -> Waiver | None:
    """Which unsent waiver a sub's signed copy, sent before we asked, most likely is: the final
    when they say final and there's one, else the newest partial (latest paid invoice)."""
    from app.ctc.engine import order_key
    ws = unsent_waivers_for_vendor(db, vendor_id)
    if not ws:
        return None
    finals = [w for w in ws if WaiverType(w.type).is_final]
    if finals and re.search(r"\bfinal\b", text, re.I):
        ws = finals
    elif [w for w in ws if not WaiverType(w.type).is_final]:
        ws = [w for w in ws if not WaiverType(w.type).is_final]
    return max(ws, key=lambda w: (w.payable.paid_date or date.min, order_key(w.payable), w.id))


# ---------------------------------------------------------------- polling

CATCH_UP_DAYS = 14


def poll_all(db: Session) -> dict:
    stats = {"mailboxes": 0, "new": 0, "kept": 0}
    boxes = db.scalars(select(Mailbox).where(Mailbox.status == "connected",
                                             Mailbox.role.in_(("sender", "listening", "readonly")))).all()
    for mb in boxes:
        stats["mailboxes"] += 1
        try:
            new, kept = poll(db, mb)
            stats["new"] += new
            stats["kept"] += kept
            mb.last_error = None
        except TokenError as exc:
            mailboxes.mark_broken(db, mb, str(exc))
        except Exception as exc:  # noqa: BLE001
            # One mailbox's problem never stops the others; it's shown on the Mailboxes page.
            log.exception("mail.poll_failed", mailbox=mb.email)
            db.rollback()
            mb = db.get(Mailbox, mb.id)
            mb.last_error = f"Last mail check failed: {type(exc).__name__}: {exc}"[:500]
        db.commit()
    try:
        stats["set_aside"] = tidy_inbox(db)
        db.commit()
    except Exception:
        log.exception("mail.tidy_failed")
        db.rollback()
    try:
        stats["unfiled"] = recheck_received(db)
        db.commit()
    except Exception:
        log.exception("mail.recheck_failed")
        db.rollback()
    try:
        stats["linked_early_copies"] = link_unsent_copies(db)
        db.commit()
    except Exception:
        log.exception("mail.link_unsent_failed")
        db.rollback()
    try:
        stats["filed"] = file_waiting_replies(db)
        db.commit()
    except Exception:
        log.exception("mail.file_waiting_failed")
        db.rollback()
    try:
        # A follow-up waiting to go out no longer asks for what just came in.
        from app.mail import reminders
        stats["follow_ups_updated"] = reminders.refresh_pending(db)
        db.commit()
    except Exception:
        log.exception("mail.refresh_follow_ups_failed")
        db.rollback()
    outbound.send_queued(db)
    db.commit()
    return stats


def tidy_inbox(db: Session) -> int:
    """Set aside stored mail that isn't about a waiver (kept under the older, wider rule): kind
    becomes "other", which the Inbox hides. Nothing is deleted; it's one click to see it."""
    n = 0
    for e in db.scalars(select(EmailMessage).where(EmailMessage.direction == "in", EmailMessage.kind == "inbound",
                                                   EmailMessage.waiver_id.is_(None),
                                                   EmailMessage.found_in.is_(None))).all():
        if e.from_addr and _domain(e.from_addr) == INTERNAL_DOMAIN:
            e.vendor_id = None
        mb = db.get(Mailbox, e.mailbox_id) if e.mailbox_id else None
        names = " ".join(a.filename for a in e.attachments)
        if TOKEN_RE.search(e.subject or "") or WAIVER_WORDS.search((e.subject or "") + " " + names):
            continue
        if mb is not None and e.provider_thread_id and db.scalar(select(EmailMessage.id).where(
                EmailMessage.mailbox_id == mb.id, EmailMessage.provider_thread_id == e.provider_thread_id,
                EmailMessage.direction == "out", EmailMessage.waiver_id.is_not(None)).limit(1)):
            continue  # a reply in one of our waiver threads
        if e.vendor_id and e.attachments and open_waivers_for_vendor(db, e.vendor_id):
            continue  # files from a sub that owes us a waiver: could be the signed copy
        e.kind = "other"
        n += 1
    return n


def recheck_received(db: Session) -> int:
    """Copies filed before replies like "forwarded to billing" were recognised: if what came in
    is our own unsigned PDF, or the sub said it isn't signed, put the waiver back to waiting.
    Each waiver is looked at once; accepted ones are never touched."""
    from app.mail import unsigned
    from app.waivers import service as waivers

    n = 0
    for w in db.scalars(select(Waiver).where(Waiver.status == WaiverStatus.RECEIVED.value,
                                             Waiver.supplier_id.is_(None))).all():
        v = dict(w.verification or {})
        if v.get("unsigned_checked") or not v.get("email_id"):
            continue
        e = db.get(EmailMessage, v["email_id"])
        reason = unsigned.reason_not_signed(db, w, e) if e is not None else None
        if reason:
            waivers.undo_received(db, w, "system:mail", reason)
            unsigned.note_reply(db, w, e, reason)
            n += 1
        else:
            w.verification = v | {"unsigned_checked": True}
    return n


def file_waiting_replies(db: Session, days: int = 45) -> int:
    """Safety net: a reply tied to a waiver that's still waiting, with a PDF or image, gets
    filed as the signed copy even if it wasn't when the mail first came in. A reply whose
    attachments weren't saved has them downloaded again first."""
    from datetime import timedelta

    since = now() - timedelta(days=days)
    filed = 0
    rows = db.scalars(select(EmailMessage).join(Waiver, EmailMessage.waiver_id == Waiver.id).where(
        EmailMessage.direction == "in", EmailMessage.is_auto_reply.is_(False), EmailMessage.kind == "inbound",
        EmailMessage.found_in.is_(None), EmailMessage.received_at >= since,
        Waiver.status.in_((WaiverStatus.SENT.value, WaiverStatus.REJECTED.value)))
        .order_by(EmailMessage.id)).all()
    for e in rows:
        w = e.waiver
        if w.status not in (WaiverStatus.SENT, WaiverStatus.REJECTED):
            continue  # filed by an earlier reply in this loop
        if w.status == WaiverStatus.REJECTED and w.received_at and e.received_at and \
                _aware(e.received_at) <= _aware(w.received_at):
            continue  # the copy that was rejected; wait for a new one
        from app.mail import replies
        fresh = 0
        if not e.attachments:
            fresh = _refetch_attachments(db, e)
        elif not replies.candidates(db, w, e)[0] and not db.scalar(select(EmailEvent.id).where(
                EmailEvent.email_id == e.id, EmailEvent.action == "refetched")):
            # Saved before pictures pasted into the email body were downloaded: fetch it once more.
            outbound.log_email(db, e, "system:mail", "refetched")
            fresh = _refetch_attachments(db, e)
        if not any(a.is_pdf or a.is_image for a in e.attachments):
            continue
        from app.mail import unsigned
        if unsigned.was_held(db, e):
            continue  # the sub said it isn't signed yet (or sent our own copy back)
        if _marked_not_signed_after(db, w, e):
            continue  # a person (or the recheck) already said what came in isn't the signed copy
        if not fresh and db.scalar(select(ReviewItem.id).where(ReviewItem.ref_type == "email",
                                                               ReviewItem.ref_id == e.id).limit(1)):
            continue  # the app already asked a person about this email (unless new files just came down)
        files = [a for a in replies.candidates(db, w, e)[0] if not replies.already_filed(db, w, a)]
        if not files:
            continue  # its files are already on file (e.g. placed on the sub's other waiver)
        reason = unsigned.reason_not_signed(db, w, e)
        if reason:
            unsigned.note_reply(db, w, e, reason)
            continue
        with db.begin_nested():
            if receive_waiver_copy(db, w, e, actor="system:mail", files=files):
                outbound.log_email(db, e, "system:mail", "filed_as_signed_copy", waiver_id=w.id)
                filed += 1
    return filed


def _marked_not_signed_after(db: Session, w: Waiver, e: EmailMessage) -> bool:
    """'Not signed yet' was clicked on this waiver after this email came in."""
    from app.db.models import WaiverEvent
    q = select(WaiverEvent.at).where(WaiverEvent.waiver_id == w.id, WaiverEvent.action == "not_signed")
    got = _aware(e.received_at) if e.received_at else None
    return any(got is None or _aware(at) >= got for at in db.scalars(q))


def link_unsent_copies(db: Session, days: int = 45) -> int:
    """Signed copies a sub sent before we asked, left unlinked (they came in before unsent
    waivers were matched): file them on the waiver we were about to send."""
    from datetime import timedelta

    from app.mail import replies
    n = 0
    since = now() - timedelta(days=days)
    for e in db.scalars(select(EmailMessage).where(
            EmailMessage.direction == "in", EmailMessage.waiver_id.is_(None), EmailMessage.vendor_id.is_not(None),
            EmailMessage.kind == "inbound", EmailMessage.is_auto_reply.is_(False),
            EmailMessage.received_at >= since).order_by(EmailMessage.id)).all():
        if not replies.candidates(db, None, e)[0]:
            continue
        words = (e.subject or "") + " " + replies.own_words(e) + " " + " ".join(a.filename or "" for a in e.attachments)
        if not WAIVER_WORDS.search(words) or open_waivers_for_vendor(db, e.vendor_id):
            continue
        w = newest_unsent(db, e.vendor_id, words)
        if w is None:
            continue
        with db.begin_nested():
            e.waiver_id, e.match_method = w.id, "sender-unsent"
            e.project_number = w.subcontract.project.number
            replies.handle(db, w, e, e.vendor_id, bool(e.found_in))
            outbound.log_email(db, e, "system:mail", "linked", waiver_id=w.id, reason="signed before we asked")
        n += 1
    return n


def _aware(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _refetch_attachments(db: Session, e: EmailMessage) -> int:
    """Download the email's files again; returns how many new ones were saved."""
    mb = db.get(Mailbox, e.mailbox_id) if e.mailbox_id else None
    if mb is None or mb.status != "connected" or not e.provider_message_id:
        return 0
    try:
        msg = mailboxes.provider_for(mb).get_message(e.provider_message_id)
    except Exception as exc:
        log.warning("mail.refetch_failed", email_id=e.id, error=str(exc)[:200])
        return 0
    have = {(a.filename, a.size) for a in e.attachments}
    new = [a for a in msg.attachments if (a.filename[:500], a.size) not in have]
    if not new:
        return 0
    folder = get_settings().data_dir / "emails" / str(e.id)
    for i, a in enumerate((_iphone_photos_as_jpeg(x) for x in new), start=len(e.attachments)):
        safe = "".join(ch for ch in Path(a.filename).name if ch.isalnum() or ch in "._- ")[-150:] or "attachment"
        path = folder / f"{i}-{safe}"
        filestore.write(db, path, a.data)
        db.add(EmailAttachment(email_id=e.id, filename=a.filename[:500], content_type=(a.content_type or "")[:100] or None,
                               size=a.size, path=str(path)))
    db.flush()
    db.refresh(e)
    return len(new)


MAX_RETRIES = 5


def poll(db: Session, mb: Mailbox) -> tuple[int, int]:
    """Read new mail. Each message is handled on its own: a deleted draft or one odd message
    never stops the rest, and the place in the mailbox is always saved."""
    provider = mailboxes.provider_for(mb)
    catch_up = mb.last_polled_at is None
    try:
        ids, cursor = provider.changes_since(mb.history_id)
    except CursorExpired:
        log.warning("mail.cursor_expired", mailbox=mb.email)
        _, cursor = provider.changes_since(None)
        ids, catch_up = [], True  # look back instead of skipping what we missed
    if catch_up:
        # After connecting (or a long gap): also look back, so nothing that arrived meanwhile
        # is missed. Already-stored messages are skipped below.
        ids = [i for i in provider.recent_ids(CATCH_UP_DAYS) if i not in ids] + ids
    from app.contacts import ai

    retries = dict(mb.retry_ids or {})
    ids = [i for i in retries if i not in ids] + ids
    budget = ai.AiBudget(10)
    kept = 0
    for n, mid in enumerate(ids, 1):
        if n % 25 == 0:
            db.commit()  # keep what's done if the app restarts partway through a long catch-up
        if db.scalar(select(EmailMessage.id).where(EmailMessage.mailbox_id == mb.id,
                                                   EmailMessage.provider_message_id == mid)):
            retries.pop(mid, None)
            continue
        try:
            with db.begin_nested():
                meta = provider.get_metadata(mid)
                full = provider.get_message(mid) if worth_reading(db, mb, meta) else None
                text = full
                if text is None and wanted_for_contacts(db, mb, meta):
                    # A vendor's own mail: read the text (no attachments) to keep their contact details current.
                    text = provider.get_message(mid, attachments=False)
                _log_contacts(db, mb, text or meta,
                              fetch_body=lambda mid=mid: provider.get_message(mid, attachments=False),
                              budget=budget)
                if full is not None and process(db, mb, full, provider):
                    kept += 1
            retries.pop(mid, None)
        except MessageGone:
            retries.pop(mid, None)  # deleted before we got to it (usually a draft)
        except TokenError:
            raise
        except Exception as exc:
            n = retries.get(mid, 0) + 1
            log.exception("mail.message_failed", mailbox=mb.email, message=mid, attempt=n)
            if n >= MAX_RETRIES:
                retries.pop(mid, None)
                mb.last_error = f"Skipped a message after {n} tries: {type(exc).__name__}: {exc}"[:500]
            else:
                retries[mid] = n
    mb.retry_ids = retries or None
    mb.history_id = cursor
    mb.last_polled_at = now()
    return len(ids), kept


def _log_contacts(db: Session, mb: Mailbox, msg: Incoming, fetch_body=None, budget=None) -> None:
    """Contact logging (section 6B) never gets in the way of handling the mail itself."""
    from app.contacts import ai
    from app.contacts.harvest import harvest

    try:
        with db.begin_nested():
            harvest(db, mb, msg, fetch_body=fetch_body, budget=budget or ai.AiBudget(3))
    except Exception:
        log.exception("contacts.harvest_failed", mailbox=mb.email, message=msg.message_id)


def wanted_for_contacts(db: Session, mb: Mailbox, meta: Incoming) -> bool:
    if mb.role == "readonly" and mb.only_to and mb.only_to.lower() not in meta.recipients_all:
        return False
    if "SENT" in meta.label_ids or meta.from_addr == mb.email:
        return False
    return vendor_for_address(db, meta.from_addr) is not None


def worth_reading(db: Session, mb: Mailbox, meta: Incoming) -> bool:
    """From the headers alone: could this message be about a waiver? Only those are downloaded
    in full, so a busy (or personal) mailbox stays quick to check."""
    readonly = mb.role == "readonly"
    if readonly and mb.only_to and mb.only_to.lower() not in meta.recipients_all:
        return False
    if TOKEN_RE.search(meta.subject or ""):
        return True
    if not readonly and (_known_thread(db, mb, meta.thread_id) is not None or _known_by_headers(db, mb, meta)):
        return True
    if "SENT" in meta.label_ids or meta.from_addr == mb.email:
        return False
    if not readonly and is_bounce(meta):
        return True
    subject_waiverish = bool(WAIVER_WORDS.search(meta.subject or ""))
    if _domain(meta.from_addr) == INTERNAL_DOMAIN:
        return subject_waiverish  # a coworker forwarding a waiver; the body says from whom
    vendor = vendor_for_address(db, meta.from_addr) or _vendor_behind(db, meta)
    if vendor is None or not _vendor_on_tracked_project(db, vendor.id):
        return False
    if _list_reply_without_tag(db, vendor, meta) is not None:
        return True
    # Attachment names aren't in the headers, so a sub that owes us a waiver (or has one about
    # to go out, which they often sign before we ask) is read in full.
    return subject_waiverish or bool(open_waivers_for_vendor(db, vendor.id) or unsent_waivers_for_vendor(db, vendor.id))


def _known_thread(db: Session, mb: Mailbox, thread_id: str) -> EmailMessage | None:
    return db.scalar(select(EmailMessage).where(EmailMessage.mailbox_id == mb.id,
                                                EmailMessage.provider_thread_id == thread_id)
                     .order_by(EmailMessage.waiver_id.is_(None), EmailMessage.id))


def process(db: Session, mb: Mailbox, msg: Incoming, provider=None) -> EmailMessage | None:
    """Store the message if it's waiver-related, match it, and act on it."""
    readonly = mb.role == "readonly"
    if readonly and mb.only_to and mb.only_to.lower() not in msg.recipients_all:
        return None  # e.g. personal mail in a mailbox that receives ap@ forwards

    known = None if readonly else (_known_thread(db, mb, msg.thread_id) or _known_by_headers(db, mb, msg))
    token = TOKEN_RE.search(msg.subject or "")

    if "SENT" in msg.label_ids or msg.from_addr == mb.email:
        if known is None:
            return None
        # Someone replied from Gmail in a Lien Waivers thread: keep it in the app's history.
        e = _store(db, mb, msg, direction="out", status="sent")
        e.kind, e.created_by = "free", "gmail"
        e.waiver_id, e.project_number, e.vendor_id = known.waiver_id, known.project_number, known.vendor_id
        return e

    sender_vendor = vendor_for_address(db, msg.from_addr)
    vendor = sender_vendor or _vendor_behind(db, msg)  # Reply-To, or who a coworker forwarded it from
    bounce = is_bounce(msg)
    has_files = any(looks_like_waiver_file(a.filename) for a in msg.attachments)
    waiverish = bool(WAIVER_WORDS.search((msg.subject or "") + " " + " ".join(a.filename for a in msg.attachments)))
    tracked_vendor = vendor is not None and _vendor_on_tracked_project(db, vendor.id)

    owes = tracked_vendor and bool(open_waivers_for_vendor(db, vendor.id) or unsent_waivers_for_vendor(db, vendor.id))
    if readonly:
        keep = bool(token) or (tracked_vendor and has_files and (waiverish or owes))
    else:
        # A sub's everyday mail (RFIs, drawings, invoices) stays in Gmail. Kept: waiver threads, [LW-]
        # tags, bounces, mail that talks about a waiver, files from a sub that owes us one, a
        # coworker forwarding waiver files, and a supplier list we asked for.
        internal_fwd = _domain(msg.from_addr) == INTERNAL_DOMAIN and has_files and waiverish
        keep = known is not None or bool(token) or bounce and _bounce_original(db, mb, msg) is not None \
            or (tracked_vendor and (waiverish or (has_files and owes))) or internal_fwd \
            or _list_reply_without_tag(db, vendor, msg) is not None
    if not keep:
        return None

    e = _store(db, mb, msg, direction="in", status="received")
    e.vendor_id = vendor.id if vendor else None
    if readonly:
        e.found_in = mb.label
    e.is_auto_reply = is_auto_reply(msg)

    if bounce and not readonly:
        _handle_bounce(db, mb, msg, e)
        return e

    sc_list = _supplier_list_thread(db, known, token) or (None if known else _list_reply_without_tag(db, vendor, msg))
    if sc_list is not None and not e.is_auto_reply and sc_list.track_suppliers:
        # A reply to our supplier-list request: read the list into yes/no questions.
        from app.suppliers import service as suppliers
        e.kind, e.match_method = "supplier_list_reply", "thread" if known else "token"
        e.project_number, e.vendor_id = sc_list.project.number, sc_list.vendor_id
        if not readonly and provider is not None:
            outbound._label(db, mb, provider, msg.thread_id)
        suppliers.handle_list_reply(db, sc_list, e)
        # A signed waiver sent along on the list thread still gets filed.
        from app.mail import replies
        if replies.candidates(db, None, e)[0] and WAIVER_WORDS.search(replies.own_words(e) + " " +
                                                                        " ".join(a.filename for a in e.attachments)):
            ws = open_waivers_for_vendor(db, sc_list.vendor_id)
            if len(ws) == 1:
                e.waiver_id = ws[0].id
                replies.handle(db, ws[0], e, sender_vendor.id if sender_vendor else None, readonly)
            elif ws:
                replies.ask(db, "unmatched_copy", e, None, f"{sc_list.vendor.name} sent a signed waiver with their "
                                                           "supplier list. Open it and link it to the right waiver.")
        outbound.log_email(db, e, "system:mail", "received", matched_by=e.match_method, found_in=e.found_in)
        return e

    w, method = _match(db, mb, msg, known, token, vendor)
    if w:
        e.waiver_id, e.match_method = w.id, method
        e.project_number = w.subcontract.project.number
        e.vendor_id = w.subcontract.vendor_id
    elif known is not None:
        e.project_number, e.vendor_id = known.project_number, known.vendor_id or e.vendor_id

    if not readonly and (w or known) and provider is not None:
        outbound._label(db, mb, provider, msg.thread_id)

    if w and not e.is_auto_reply:
        from app.mail import replies
        replies.handle(db, w, e, sender_vendor.id if sender_vendor else None, readonly)
    elif w is None and not e.is_auto_reply and tracked_vendor and (has_files or waiverish):
        # From a sub, about a waiver, but it can't be tied to one: never left silent.
        from app.mail import replies
        what = "sent files" if has_files else "emailed about a waiver"
        replies.ask(db, "unmatched_copy", e, None, f"{vendor.name} {what} on a new email "
                                                   f'("{(msg.subject or "no subject")[:80]}"), and it isn\'t clear which '
                                                   "waiver it's for. Open it and link it to the right waiver.")
    outbound.log_email(db, e, "system:mail", "received", matched_by=method, found_in=e.found_in)
    return e


def _supplier_list_thread(db: Session, known: EmailMessage | None, token) -> Subcontract | None:
    ref = None
    if token and token.group(1).upper() == "SD":
        ref = token.group(2)
    elif known is not None and known.kind == "supplier_list" and (known.token or "").upper().startswith("SD-"):
        ref = known.token.split("-", 1)[1]
    return db.get(Subcontract, int(ref)) if ref and ref.isdigit() else None


def _vendor_on_tracked_project(db: Session, vendor_id: int) -> bool:
    return db.scalar(select(Subcontract.id).join(Project).where(Subcontract.vendor_id == vendor_id,
                                                                Project.is_tracked.is_(True)).limit(1)) is not None


def _match(db: Session, mb: Mailbox, msg: Incoming, known: EmailMessage | None, token, vendor: Vendor | None):
    """Thread, then [LW-] tag, then the sender's open waiver. Each sub has one thread per job
    that carries every waiver, so a reply on it goes to that job's open waiver: the only one, or
    their final when they say "final", else the newest. A thread or tag pointing at a waiver
    that's accepted or cancelled moves on to the open one. With nothing open, a signed copy goes
    to the waiver we were about to send."""
    from app.ctc.engine import order_key

    has_files = any(looks_like_waiver_file(a.filename) or a.filename.lower().endswith(".pdf") for a in msg.attachments)
    text = (msg.subject or "") + " " + (msg.body_text or "")[:2000] + " " + " ".join(a.filename for a in msg.attachments)
    says_final = bool(re.search(r"\bfinal\b", text, re.I))
    found, how = None, None
    if known is not None and known.waiver_id:
        found, how = db.get(Waiver, known.waiver_id), "thread"
    elif token and token.group(1).upper() == "LW":
        found, how = db.get(Waiver, int(token.group(2))), "token"

    def pick(ws: list[Waiver]) -> Waiver | None:
        if not ws:
            return None
        finals = [w for w in ws if WaiverType(w.type).is_final]
        if says_final and finals:
            ws = finals
        return max(ws, key=lambda w: (_aware(w.sent_at or w.created_at), order_key(w.payable), w.id))

    if found is not None and found.supplier_id is None:
        sc = found.subcontract
        open_here = [w for w in open_waivers_for_vendor(db, sc.vendor_id) if w.subcontract_id == sc.id]
        is_open = found.status in (WaiverStatus.SENT, WaiverStatus.REJECTED)
        if is_open and (len(open_here) == 1 or not open_here):
            return found, how
        if open_here:
            chosen = pick(open_here)
            if chosen.id == found.id:
                return found, how
            suffix = "-final" if says_final and WaiverType(chosen.type).is_final and not WaiverType(found.type).is_final \
                else "-moved"
            if not is_open and not has_files and found.status in (WaiverStatus.RECEIVED,):
                return found, how  # words about the copy we're reviewing
            return chosen, f"{how}{suffix}"  # match_method holds 30 characters
        if found.status in (WaiverStatus.ACCEPTED, WaiverStatus.VOID, WaiverStatus.RECEIVED) and has_files:
            unsent = [w for w in unsent_waivers_for_vendor(db, sc.vendor_id) if w.subcontract_id == sc.id]
            w = newest_unsent(db, sc.vendor_id, text) if unsent else None
            if w is not None and w.subcontract_id == sc.id:
                return w, f"{how}-unsent"
        return found, how
    if found is not None:
        return found, how

    sub_vendor = vendor.id if vendor is not None else None
    open_ws = open_waivers_for_vendor(db, sub_vendor) if sub_vendor else []
    if len(open_ws) == 1:
        return open_ws[0], "sender"
    if open_ws:
        by_sc = {w.subcontract_id for w in open_ws}
        if len(by_sc) == 1:  # one job: the same rule as on its thread
            return pick(open_ws), "sender"
        named = [w for w in open_ws if names_job(text, w.subcontract.project)]
        if len({w.subcontract_id for w in named}) == 1:  # the email names the job
            return pick(named), "sender-job"
        if has_files:
            # Several jobs and no way to tell from the email: the files are read, and each goes
            # to the waiver it matches (file_each). Nothing is filed on a guess alone.
            return pick(open_ws), "sender-guess"
    if not open_ws and has_files and sub_vendor:
        # Sent before we asked (subs often send their waiver with the payment): the waiver we
        # were about to send them.
        w = newest_unsent(db, sub_vendor, text)
        if w is not None:
            return w, "sender-unsent"
    return None, None


def _known_by_headers(db: Session, mb: Mailbox, msg: Incoming) -> EmailMessage | None:
    """Their mail system broke the thread, but In-Reply-To/References still name our email."""
    for rfc in re.findall(r"<[^>]+>", " ".join(x for x in (msg.in_reply_to, msg.references) if x)):
        e = db.scalar(select(EmailMessage).where(EmailMessage.rfc_message_id == rfc, EmailMessage.mailbox_id == mb.id,
                                                 EmailMessage.direction == "out"))
        if e is not None:
            return e
    return None


FORWARDED_FROM = re.compile(r"^\s*from:\s*.*?<?([\w.+-]+@[\w-]+(?:\.[\w-]+)+)>?", re.I | re.M)


def _vendor_behind(db: Session, msg: Incoming) -> Vendor | None:
    """The sub behind a no-reply service (its Reply-To) or a coworker's forward ("From:" line)."""
    reply_to = msg.headers.get("reply-to")
    if reply_to:
        import email.utils
        for _, addr in email.utils.getaddresses([reply_to]):
            v = vendor_for_address(db, addr) if addr else None
            if v:
                return v
    if _domain(msg.from_addr) == INTERNAL_DOMAIN:
        for addr in FORWARDED_FROM.findall(msg.body_text or ""):
            v = vendor_for_address(db, addr)
            if v:
                return v
    return None


def _list_reply_without_tag(db: Session, vendor: Vendor | None, msg: Incoming) -> Subcontract | None:
    """A new email (no tag) from a sub we asked for a supplier list, about its suppliers."""
    if vendor is None or not re.search(r"supplier|sub-?tier|vendor list", (msg.subject or "") + " " +
                                       (msg.body_text or "")[:3000], re.I):
        return None
    scs = db.scalars(select(Subcontract).where(Subcontract.vendor_id == vendor.id,
                                               Subcontract.supplier_list_status == "requested")).all()
    return scs[0] if len(scs) == 1 else None


def _iphone_photos_as_jpeg(a):
    """iPhone photos (HEIC) become JPEGs so they can be previewed, checked and put in the download."""
    from app.mail.provider import InAttachment
    name = a.filename or ""
    if not (name.lower().endswith((".heic", ".heif")) or (a.content_type or "").lower() in ("image/heic", "image/heif")):
        return a
    try:
        import io

        import pillow_heif
        from PIL import Image
        pillow_heif.register_heif_opener()
        out = io.BytesIO()
        Image.open(io.BytesIO(a.data)).convert("RGB").save(out, "JPEG", quality=90)
        return InAttachment(name.rsplit(".", 1)[0] + ".jpg", "image/jpeg", out.getvalue())
    except Exception:
        log.warning("mail.heic_convert_failed", filename=name)
        return a


def _store(db: Session, mb: Mailbox, msg: Incoming, direction: str, status: str) -> EmailMessage:
    def cut(s, n):
        return s[:n] if s else s
    e = EmailMessage(
        mailbox_id=mb.id, direction=direction, kind="inbound" if direction == "in" else "free", status=status,
        provider_message_id=msg.message_id, provider_thread_id=msg.thread_id,
        rfc_message_id=cut(msg.rfc_message_id, 500), in_reply_to=cut(msg.in_reply_to, 500), references=msg.references,
        from_addr=cut(msg.from_addr, 255), from_name=cut(msg.from_name, 255),
        to_addrs=msg.to, cc_addrs=msg.cc, subject=cut(msg.subject, 1000), body_text=msg.body_text,
        received_at=msg.date or now(), sent_at=msg.date if direction == "out" else None,
    )
    m = TOKEN_RE.search(msg.subject or "")
    if m:
        e.token = f"{m.group(1).upper()}-{m.group(2)}"
    db.add(e)
    db.flush()
    folder = get_settings().data_dir / "emails" / str(e.id)
    for a in (_iphone_photos_as_jpeg(x) for x in msg.attachments):
        folder.mkdir(parents=True, exist_ok=True)
        safe = "".join(ch for ch in Path(a.filename).name if ch.isalnum() or ch in "._- ")[-150:] or "attachment"
        path = folder / safe
        i = 1
        while path.exists():
            path = folder / f"{i}-{safe}"
            i += 1
        filestore.write(db, path, a.data)
        db.add(EmailAttachment(email_id=e.id, filename=a.filename[:500], content_type=(a.content_type or "")[:100] or None,
                               size=a.size,
                               path=str(path)))
    db.flush()
    db.refresh(e)
    return e


# ---------------------------------------------------------------- acting on mail

def receive_waiver_copy(db: Session, w: Waiver, e: EmailMessage, actor: str,
                        attachment: EmailAttachment | None = None, files: list | None = None) -> bool:
    """File the returned copy against the waiver and run the advisory check. Only usable files
    count (not our own PDF, logos or empty files). With several files, each one goes to the
    waiver it is (see file_each). Given one attachment (a person clicked File), just that one."""
    from app.mail import replies

    if w.status in (WaiverStatus.ACCEPTED, WaiverStatus.VOID):
        return False
    if attachment is not None:
        from app.mail import verify
        return _file_one(db, w, e, actor, attachment, verify.verify(w, attachment), w)
    if files is None:
        files = replies.candidates(db, w, e)[0]
    return w.id in file_each(db, w, e, actor, files).filed


# ---------------------------------------------------------------- which waiver a file is

def candidate_waivers(db: Session, w: Waiver) -> list[Waiver]:
    """Every waiver a signed file from this sub could be: still owed (sent or sent back) or not
    sent yet, on any of their tracked jobs. The matched waiver comes first."""
    vid = w.subcontract.vendor_id
    out = {w.id: w} if w.status not in (WaiverStatus.ACCEPTED, WaiverStatus.VOID) else {}
    for x in open_waivers_for_vendor(db, vid) + unsent_waivers_for_vendor(db, vid):
        out.setdefault(x.id, x)
    return list(out.values())


def _job_words(project: Project) -> list[str]:
    """How a job may be written on a form or in an email: its number, its name, and its name
    without the city ("Cannon Creek - Dunlap, TN" -> "cannon creek")."""
    words = [str(project.number or "").lower()]
    name = (project.name or "").lower().strip()
    if name:
        words += [name, re.split(r"\s+[-–]\s+", name)[0].strip()]
    return [x for x in words if len(x) >= 4]


def names_job(text: str, project: Project) -> bool:
    text = (text or "").lower()
    return bool(text) and any(x in text or (len(text) >= 6 and text in x) for x in _job_words(project))


def best_fit(found: dict, ws: list[Waiver]) -> Waiver | None:
    """The waiver whose amount, through date, form and job match what the file says. None when
    nothing fits well or two fit equally (then a person decides)."""
    from app.mail import verify
    amt = verify._to_decimal(found.get("amount"))
    thr = found.get("through_date")
    typ = found.get("waiver_type")
    job = found.get("project_name_on_form") or ""
    scored = []
    for x in ws:
        t = WaiverType(x.type)
        score = 0
        if amt is not None and x.amount is not None and amt == x.amount:
            score += 3
        if thr and x.through_date and not t.is_final and thr == x.through_date.isoformat():
            score += 3
        if typ and typ != "unknown" and typ == t.value.lower():
            score += 1
        if job and names_job(job, x.subcontract.project):
            score += 2
        scored.append((score, x))
    scored.sort(key=lambda i: -i[0])
    if not scored or scored[0][0] < 3 or (len(scored) > 1 and scored[1][0] == scored[0][0]):
        return None
    return scored[0][1]


def _file_one(db: Session, w: Waiver, e: EmailMessage, actor: str, att: EmailAttachment, result: dict,
              read_for: Waiver) -> bool:
    """File one signed copy on waiver w. result is the automatic check, made against read_for;
    when that's another waiver, the problems are worked out again against w."""
    from app.mail import verify
    from app.waivers import service as waivers

    data = filestore.read(db, att.path)
    if not data or w.status in (WaiverStatus.ACCEPTED, WaiverStatus.VOID):
        return False
    unsent = w.status in (WaiverStatus.DRAFT, WaiverStatus.NEEDS_REVIEW)
    try:
        waivers.mark_received(db, w, actor, att.filename, data)
    except ValueError:
        return False
    found = result.get("found")
    tmpl = waivers.registry().templates.get(w.template_key or "")
    notary = tmpl is None or tmpl.notary_required
    if found is not None and (read_for.id != w.id or not notary):
        found = dict(found)
        if read_for.id != w.id and found.get("project_name_on_form"):
            found["project_matches"] = names_job(found["project_name_on_form"], w.subcontract.project)
        result = dict(result) | {"found": found}
        result["problems"] = verify.compare(w, found, notary_required=notary)
        result["status"] = "issues" if result["problems"] else "looks_good"
    w.verification = result | {"email_id": e.id, "attachment_id": att.id}
    waivers.log_event(db, w, actor, "checked", note=result.get("status"))
    waivers.apply_signed_values(db, w, actor)
    waivers.straighten(db, w, (found or {}).get("upright_turn"), actor)
    if unsent:
        waivers.settle_early_copy(db, w, actor)
    return True


@dataclass
class Filed:
    filed: dict          # waiver id -> attachment filed on it
    handled: set         # attachment ids taken care of (filed, a supplier's, or not a waiver)


def file_each(db: Session, w: Waiver, e: EmailMessage, actor: str, files: list, sure: bool = True) -> Filed:
    """Every signed file in the email goes where it belongs. Each one is read (the automatic
    check): a supplier's waiver goes under that supplier, and the sub's own go to the waiver
    each one matches (amount, through date, form, job), so two waivers signed in one email
    are both filed. w, the waiver the email was matched to, takes a file nothing else fits.
    Without the check, the first file goes to w (only when the match is sure), as before."""
    from app.mail import verify
    from app.suppliers import service as suppliers

    tracked = bool(suppliers.active(db, w.subcontract))
    cands = candidate_waivers(db, w)
    out = Filed({}, set())
    not_waivers = []
    for att in files:
        result = verify.verify(w, att)
        found = result.get("found")
        if found is None:
            s = suppliers.supplier_named_in(db, w.subcontract, att.filename) if tracked else None
            if s is not None:
                suppliers.file_supplier_waiver(db, w, s, att, result | {"found": {}}, actor)
                out.handled.add(att.id)
            elif sure and w.id not in out.filed and _file_one(db, w, e, actor, att, result, w):
                out.filed[w.id] = att
                out.handled.add(att.id)
            continue
        if found.get("is_supplier_waiver") and tracked:
            s = suppliers.match_supplier(db, w.subcontract, found.get("signer_company"))
            if s is not None:
                suppliers.file_supplier_waiver(db, w, s, att, result, actor)
            else:
                upsert_review(db, "supplier_waiver_unknown", "email", e.id, w.subcontract.project.number,
                              f"A supplier waiver from {found.get('signer_company') or 'an unknown company'} came in with "
                              f"{w.subcontract.vendor.name}'s email, but they aren't on {w.subcontract.vendor.name}'s "
                              "supplier list. Add them, then file it from the email.", True)
            out.handled.add(att.id)
            continue
        if found.get("is_lien_waiver", True) is False:
            not_waivers.append((att, result))
            continue
        left = [c for c in cands if c.id not in out.filed]
        target = best_fit(found, left) if len(cands) > 1 else None
        if target is None and w.id not in out.filed and (sure or len(cands) == 1):
            target = w
        if target is not None and _file_one(db, target, e, actor, att, result, w):
            out.filed[target.id] = att
            out.handled.add(att.id)
    # Files the check says aren't a lien waiver (an invoice, a check stub) are left alone, unless
    # nothing else came: then the first one is filed anyway and the check's note says what it is.
    for att, result in not_waivers:
        if not out.filed and sure and _file_one(db, w, e, actor, att, result, w):
            out.filed[w.id] = att
        out.handled.add(att.id)
    return out


def _bounce_original(db: Session, mb: Mailbox, msg: Incoming) -> EmailMessage | None:
    refs = " ".join(x for x in (msg.in_reply_to, msg.references) if x)
    for rfc in re.findall(r"<[^>]+>", refs):
        e = db.scalar(select(EmailMessage).where(EmailMessage.rfc_message_id == rfc, EmailMessage.direction == "out"))
        if e:
            return e
    known = _known_thread(db, mb, msg.thread_id)
    if known and known.direction == "out":
        return known
    # Gmail bounces quote the failed address in the body; match it to a recent send.
    addrs = {a.lower() for a in re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", msg.body_text or "")}
    if addrs:
        recent = db.scalars(select(EmailMessage).where(EmailMessage.direction == "out", EmailMessage.status == "sent",
                                                       EmailMessage.mailbox_id == mb.id)
                            .order_by(EmailMessage.id.desc()).limit(200))
        for e in recent:
            if addrs & {a.lower() for a in (e.to_addrs or [])}:
                return e
    return None


def _handle_bounce(db: Session, mb: Mailbox, msg: Incoming, e: EmailMessage) -> None:
    original = _bounce_original(db, mb, msg)
    e.kind = "bounce"
    if original is None:
        return
    original.status = "bounced"
    original.error = "Bounced: " + (msg.subject or "")[:200]
    outbound.log_email(db, original, "system:mail", "bounced", bounce_email_id=e.id)
    e.waiver_id, e.vendor_id, e.project_number = original.waiver_id, original.vendor_id, original.project_number
    v = original.vendor
    if v:
        v.last_bounce_at = now()
        v.last_bounce_address = (original.to_addrs or [None])[0]
        others = set()
        for sc in db.scalars(select(Subcontract).where(Subcontract.vendor_id == v.id)):
            others |= {x for x in (sc.billing_email, sc.pm_email, sc.estimator_email, sc.foreman_email) if x}
        from app.contacts.service import vendor_contacts
        others |= {c.email for c in vendor_contacts(db, v.id)}
        others -= {a.lower() for a in (original.to_addrs or [])}
        suggestion = f" Other addresses on file: {', '.join(sorted(others))}." if others else ""
        upsert_review(db, "email_bounced", "email", original.id, original.project_number,
                      f"Email to {v.name} ({', '.join(original.to_addrs or [])}) bounced.{suggestion} "
                      "Fix the address on the draft and resend.", True)
