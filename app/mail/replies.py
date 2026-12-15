"""What to do with a sub's reply once it's tied to a waiver.

The rules, in order:
- The usable files are PDFs and photos that aren't empty, aren't our own unsigned PDF coming
  back, aren't email-signature logos, and aren't repeats of each other.
- A reply that only says "forwarded to billing" / "will sign" (with no real file, or a file the
  automatic check says isn't signed) keeps the waiver waiting, with a note.
- Anything the app can't settle on its own becomes a Quick question instead of staying silent:
  a reply with a question and no file, a file it can't read (.docx, .zip...), "attached" with
  nothing attached, a link to DocuSign/Drive, extra signed files, a copy for a cancelled waiver,
  a file from a different company than the waiver's, the same file we already sent back.
"""
from __future__ import annotations

import hashlib
import re

from sqlalchemy.orm import Session

from app.db.models import EmailAttachment, EmailMessage, Waiver
from app.services import filestore
from app.services.reviews import upsert_review
from app.waivers.types import WaiverStatus

# Named like a logo. Generic names ("image001.png", "Outlook-xyz.png", "embedded-image-1.jpg") aren't
# enough: Outlook and phones name every pasted picture that way, signed waivers included, so
# those are told apart by size and shape (looks_like_logo).
LOGO = re.compile(r"^(logo|signature|sig\d*|facebook|twitter|linkedin|instagram|x-logo)[\w-]*\.(png|jpe?g|gif)$", re.I)
SMALL_IMAGE = 15_000      # bytes; real photos of a signed page are far bigger than a logo
TINY_FILE = 16       # bytes; an empty or broken file
LINKS = re.compile(r"https?://\S*(docusign|dropbox|drive\.google|onedrive|sharepoint|box\.com|wetransfer|adobe|"
                   r"dochub|pandadoc|hellosign)\S*", re.I)
SAYS_ATTACHED = re.compile(r"\b(attached|attaching|see attachment|enclosed|here (it )?is|here you go)\b", re.I)
UNREADABLE = (".doc", ".docx", ".zip", ".rar", ".7z", ".xls", ".xlsx", ".pages", ".odt", ".heic", ".heif")


def looks_like_logo(data: bytes) -> bool:
    """An email-signature picture rather than a photo of a signed page: small, or a wide strip.
    Outlook names pasted signature pictures plain "image.png", so the name alone can't tell."""
    try:
        import io

        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            w, h = im.size
    except Exception:
        return False
    return max(w, h) < 600 or w > 3 * h or h > 3 * w


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_pdf_bytes(data: bytes) -> bool:
    return data[:5] == b"%PDF-"


def candidates(db: Session, w: Waiver | None, e: EmailMessage) -> tuple[list[EmailAttachment], list[EmailAttachment], bool]:
    """(files that could be the signed copy, files the app can't read, whether our own PDF came back)."""
    from app.mail.unsigned import our_pdf_digests

    ours = our_pdf_digests(db, w) if w is not None else set()
    seen, good, unreadable, came_back = set(), [], [], False
    for a in e.attachments:
        data = filestore.read(db, a.path) or b""
        name = a.filename or ""
        pdf = a.is_pdf or is_pdf_bytes(data)
        image = a.is_image and not name.lower().endswith((".heic", ".heif"))
        if not (pdf or image):
            if name.lower().endswith(UNREADABLE) or (a.content_type or "").startswith("application/"):
                unreadable.append(a)
            continue
        if not data or (len(data) < TINY_FILE and not is_pdf_bytes(data)):
            continue  # empty or broken
        if image and (LOGO.match(name) or len(data) < SMALL_IMAGE or looks_like_logo(data)):
            continue  # email-signature logo
        h = digest(data)
        if h in ours:
            came_back = True
            continue
        if h in seen:
            continue
        seen.add(h)
        good.append(a)
    good.sort(key=lambda a: (not (a.is_pdf or is_pdf_bytes(filestore.read(db, a.path) or b"")),))
    return good, unreadable, came_back


def own_words(e: EmailMessage) -> str:
    from app.mail.unsigned import own_words as words
    return words(e)


def ask(db: Session, kind: str, e: EmailMessage, w: Waiver | None, text: str) -> None:
    project = w.subcontract.project.number if w is not None else e.project_number
    upsert_review(db, kind, "email", e.id, project, text, True)


def who(w: Waiver | None, e: EmailMessage) -> str:
    if w is not None:
        return w.subcontract.vendor.name
    return e.from_name or e.from_addr or "Someone"


def same_as_sent_back(db: Session, w: Waiver, files: list[EmailAttachment]) -> bool:
    """The sub sent the exact file we already sent back."""
    from sqlalchemy import select

    from app.db.models import WaiverEvent
    if w.status != WaiverStatus.REJECTED:
        return False
    old = db.scalar(select(WaiverEvent).where(WaiverEvent.waiver_id == w.id, WaiverEvent.action == "received")
                    .order_by(WaiverEvent.id.desc()))
    from app.waivers.service import original_file
    path = original_file(db, w) if w.signed_pdf_path else None  # the file as sent, not the Letter copy
    if not path and old is not None and old.details:
        return False
    rejected = filestore.read(db, path) if path else None
    return bool(rejected) and any(digest(filestore.read(db, a.path) or b"") == digest(rejected) for a in files)


def handle(db: Session, w: Waiver, e: EmailMessage, sender_vendor_id: int | None, readonly: bool) -> None:
    """A reply tied to waiver w (by thread, tag or sender). File it, hold it, or ask about it."""
    from app.mail import unsigned

    name = w.subcontract.vendor.name
    files, unreadable, came_back = candidates(db, w, e)
    words = own_words(e)
    if files and not readonly and not_a_waiver(db, w, files):
        files = []  # only pictures, and none of them is a lien waiver: read it as a text reply

    if w.status == WaiverStatus.VOID:
        if files:
            ask(db, "copy_for_cancelled", e, w, f"{name} sent a signed copy for waiver #{w.id}, which was cancelled. "
                                                f"Open it to restore the waiver or file it elsewhere.")
        elif words.strip() and not readonly:
            _respond(db, w, e, words, sender_vendor_id, name)
        return
    if w.status == WaiverStatus.ACCEPTED:
        if files:
            ask(db, "copy_after_accepted", e, w, f"{name} sent another signed copy for waiver #{w.id}, which is already "
                                                 "accepted. Is it for a different waiver?")
        elif words.strip() and not readonly:
            _respond(db, w, e, words, sender_vendor_id, name)
        return
    if sender_vendor_id and sender_vendor_id != w.subcontract.vendor_id and files:
        ask(db, "other_company", e, w, f"A file from {e.from_addr} came in on {name}'s waiver #{w.id}, but that address "
                                       "belongs to a different sub. Open it and file it where it belongs.")
        return
    if readonly and not files:
        return  # words only, in a mailbox we just read (ap@): nothing to answer from here

    if not files and (e.match_method or "").endswith("-guess"):
        if words.strip():
            ask(db, "unmatched_copy", e, None, f"{name} emailed about a waiver on a new email, and it isn't clear "
                                               "which job it's for. Open it and link it to the right waiver.")
        return
    if not files:
        if came_back:
            said = unsigned.reason_from_words(words)
            unsigned.note_reply(db, w, e, "They sent back our own unsigned copy." + (f" {said}" if said else ""))
            _respond(db, w, e, words, sender_vendor_id, name, noted=True)
        elif unsigned.NOT_SIGNED.search(words):
            unsigned.note_reply(db, w, e, unsigned.reason_from_words(words) or "They replied without a signed copy.")
            _respond(db, w, e, words, sender_vendor_id, name, noted=True)
        elif LINKS.search(words):
            ask(db, "signed_by_link", e, w, f"{name} sent a link instead of a file for waiver #{w.id} "
                                            "(DocuSign, Drive or similar). Open it and save the signed copy.")
        elif unreadable:
            names = ", ".join(a.filename for a in unreadable[:3])
            ask(db, "unreadable_file", e, w, f"{name} sent {names} for waiver #{w.id}, which the app can't read as a "
                                             "signed copy. Open it.")
        elif SAYS_ATTACHED.search(words):
            ask(db, "nothing_attached", e, w, f"{name} says it's attached, but nothing came with their email for "
                                              f"waiver #{w.id}. Ask them to resend.")
        elif words.strip():
            if not _respond(db, w, e, words, sender_vendor_id, name):
                ask(db, "sub_replied", e, w, f'{name} replied about waiver #{w.id}: "{words.strip()[:160]}"')
        return

    if same_as_sent_back(db, w, files):
        unsigned.note_reply(db, w, e, "They sent the same copy we sent back.")
        return
    new = [a for a in files if not already_filed(db, w, a)]
    if not new:
        return  # copies we already have (the same email reached ap@ too, or they sent it again)
    files = new
    held = unsigned.hold_reason(db, w, e, files, words)
    if held:
        unsigned.note_reply(db, w, e, held)
        return
    from app.mail.inbound import file_each
    sure = not (e.match_method or "").endswith("-guess")
    done = file_each(db, w, e, "system:mail", files, sure=sure)
    if w.id in done.filed and unsigned.NOT_SIGNED.search(words):
        # Filed, but what they wrote suggests it may not be signed: say so next to it.
        w.verification = dict(w.verification or {}) | {
            "note": unsigned.reason_from_words(words) or "Their email suggests it may not be signed yet."}
    if readonly and done.filed:
        for wid in done.filed:
            x = db.get(Waiver, wid)
            from app.waivers import service as waivers
            waivers.log_event(db, x, "system:mail", "note", note=f"Signed copy found in {e.found_in}")
    extra = [a for a in files if a.id not in done.handled]
    if extra:
        if done.filed:
            ws = ", ".join(f"#{i}" for i in done.filed)
            ask(db, "extra_files", e, w, f"{name}'s email had {len(files)} signed files; filed to waiver {ws}. "
                                         f"Open it to file {', '.join(a.filename for a in extra[:3])}.")
        else:
            ask(db, "unmatched_copy", e, w, f"{name} sent {', '.join(a.filename for a in extra[:3])}, but it isn't "
                                            "clear which waiver it's for. Open it and link it to the right waiver.")


def already_filed(db: Session, w: Waiver, a: EmailAttachment) -> bool:
    """The exact file is already on file as one of this sub's signed copies."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import select

    from app.db.models import Subcontract, WaiverEvent
    data = filestore.read(db, a.path)
    if not data:
        return False
    h = digest(data)
    since = datetime.now(timezone.utc) - timedelta(days=365)
    for ev in db.scalars(select(WaiverEvent).join(Waiver, WaiverEvent.waiver_id == Waiver.id)
                         .join(Subcontract, Waiver.subcontract_id == Subcontract.id)
                         .where(Subcontract.vendor_id == w.subcontract.vendor_id, WaiverEvent.action == "received",
                                WaiverEvent.at >= since)):
        path = (ev.details or {}).get("original")
        if path and (old := filestore.read(db, path)) and len(old) == len(data) and digest(old) == h:
            return True
    return False


def not_a_waiver(db: Session, w: Waiver, files: list[EmailAttachment]) -> bool:
    """Every file is a picture and the automatic check says none is a lien waiver. PDFs are
    never second-guessed here, and without the check (no key, or it failed) nothing changes."""
    from app.mail import verify
    if any(a.is_pdf or (a.content_type or "") == "application/pdf" for a in files):
        return False
    for a in files:
        filestore.ensure(db, a.path)
        found = verify.verify(w, a).get("found")
        if not found or found.get("is_lien_waiver"):
            return False
    return True


def _respond(db: Session, w: Waiver, e: EmailMessage, words: str, sender_vendor_id: int | None, name: str,
             noted: bool = False) -> bool:
    """A reply without a signed copy: draft our answer, wait quietly, or (returns False) leave it
    to a person. Replies from a different company are always left to a person."""
    from app.mail import answer
    if sender_vendor_id and sender_vendor_id != w.subcontract.vendor_id:
        return False
    d = answer.respond(db, w, e, words, noted=noted)
    if d is None:
        return False
    if d.action == "check_first":
        ask(db, "sub_replied", e, w, f'{name} asked about waiver #{w.id}: "{words.strip()[:160]}" '
                                     f"Check first: {d.check or 'confirm the facts in the reply'} "
                                     "A suggested reply is waiting in Ready to send.")
    return True
