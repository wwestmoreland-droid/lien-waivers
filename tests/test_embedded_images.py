"""A signed waiver pasted into the body of the email (not attached) is picked up too."""
import base64
from types import SimpleNamespace

from app.mail.gmail import GmailProvider
from app.mail.provider import InAttachment
from app.waivers.types import WaiverStatus
from tests.test_email_e2e import mail, send_request  # noqa: F401
from tests.test_reply_scenarios import W, photo, reply


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode()


def provider_returning(message: dict, attachment_data: dict) -> GmailProvider:
    g = GmailProvider("contracts@buildoutpros.com", "token")

    def call(method, path, **kw):
        if "/attachments/" in path:
            return {"data": attachment_data[path.rsplit("/", 1)[-1]]}
        return message
    g._call = call
    return g


def test_gmail_reads_pictures_pasted_into_the_body():
    pasted = photo()
    inline_html = photo((800, 1000))
    msg = {"id": "m1", "threadId": "t1", "labelIds": ["INBOX"], "payload": {
        "mimeType": "multipart/related", "headers": [{"name": "From", "value": "Dana <ap@deltafire.com>"},
                                                     {"name": "Subject", "value": "waiver"}],
        "parts": [
            {"mimeType": "text/html", "body": {"data": b64url(
                b'<p>Signed waiver below</p><img src="cid:abc"><img src="data:image/jpeg;base64,'
                + base64.b64encode(inline_html) + b'">')}},
            {"mimeType": "image/jpeg", "filename": "", "body": {"attachmentId": "A1"},
             "headers": [{"name": "Content-ID", "value": "<abc>"}]},
        ]}}
    got = provider_returning(msg, {"A1": b64url(pasted)}).get_message("m1")
    names = [a.filename for a in got.attachments]
    assert names == ["embedded-image-1.jpg", "embedded-image-2.jpg"]
    assert got.attachments[0].data == pasted and got.attachments[1].data == inline_html
    assert "Signed waiver below" in got.body_text


def test_outlook_pasted_photo_named_like_a_logo_is_filed(mail):
    """Outlook names every pasted picture image001.png: a full-page photo is still the waiver."""
    w, e = send_request(mail)
    reply(mail, e, body="See signed waiver below", attachments=[
        InAttachment("image001.png", "image/png", photo((120, 40), "PNG")),   # their signature logo
        InAttachment("image002.jpg", "image/jpeg", photo())])                  # the signed page
    w = W(mail.db, w)
    assert w.status == WaiverStatus.RECEIVED and w.verification["filename"] == "image002.jpg"


def test_an_earlier_email_is_downloaded_again_for_its_pasted_picture(mail, monkeypatch):
    """Saved before pasted pictures were read (only its logo came through): fetched once more."""
    from app.mail import inbound
    db = mail.db
    w, e = send_request(mail)
    m = reply(mail, e, body="Signed waiver below",
              attachments=[InAttachment("image001.png", "image/png", photo((120, 40), "PNG"))])
    assert W(db, w).status == WaiverStatus.SENT
    # As if saved before this change: never downloaded again.
    from sqlalchemy import delete

    from app.db.models import EmailEvent
    db.execute(delete(EmailEvent).where(EmailEvent.action == "refetched"))
    db.commit()
    page = InAttachment("embedded-image-2.jpg", "image/jpeg", photo())
    full = SimpleNamespace(attachments=[InAttachment("image001.png", "image/png", photo((120, 40), "PNG")), page])
    calls = []
    monkeypatch.setattr(mail.box, "get_message", lambda mid, attachments=True: calls.append(mid) or full,
                        raising=False)
    from app.mail import mailboxes
    monkeypatch.setattr(mailboxes, "provider_for", lambda mb: mail.box)
    inbound.poll_all(db)
    inbound.poll_all(db)
    w = W(db, w)
    assert w.status == WaiverStatus.RECEIVED and w.verification["filename"] == "embedded-image-2.jpg"
    assert len(calls) == 1 and m is not None
