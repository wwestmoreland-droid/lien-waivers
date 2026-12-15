"""A sub's signed waiver that arrives before we sent the request is filed, not left unlinked."""
from sqlalchemy import select

from app.db.models import EmailMessage, Waiver
from app.mail import inbound
from app.services import today
from app.waivers.types import WaiverStatus
from tests.test_email_e2e import mail, pay, request_email  # noqa: F401
from tests.test_reply_scenarios import SIGNED, W, go


def test_signed_copy_before_the_request_goes_out(mail):
    """Like J&K Drywall: they emailed their unconditional release with the payment, to ap@,
    while our request was still sitting in Ready to send."""
    db = mail.db
    w = pay(mail)
    req = request_email(db, w)
    assert W(db, w).status == WaiverStatus.DRAFT and req.status == "draft"
    go(mail, from_addr="ap@deltafire.com", to=["ap@buildoutpros.com"],
       subject="Unconditional Progress Release Thru 10-31-26 -- Delta Fire", body="Thank you for the prompt payment.",
       attachments=[SIGNED])
    ww = W(db, w)
    assert ww.status == WaiverStatus.RECEIVED and ww.signed_pdf_path
    assert db.get(EmailMessage, req.id).status == "discarded"  # no need to ask for it now
    assert w.id not in [t.waiver.id for t in today.ready_to_send(db) if t.waiver is not None]
    assert ww.id in [x.id for x in today.signed_back(db)]  # waiting for your review


def test_without_a_file_it_isnt_filed(mail):
    db = mail.db
    w = pay(mail)
    go(mail, from_addr="ap@deltafire.com", subject="Release question", body="Do you need a release this month?")
    assert W(db, w).status == WaiverStatus.DRAFT


def test_copies_that_came_in_earlier_are_linked_on_the_next_check(mail, monkeypatch):
    db = mail.db
    w = pay(mail)
    real = inbound.newest_unsent
    monkeypatch.setattr(inbound, "newest_unsent", lambda *a, **k: None)  # how it worked before this fix
    go(mail, from_addr="ap@deltafire.com", subject="Unconditional release", body="Attached.", attachments=[SIGNED])
    e = db.scalars(select(EmailMessage).where(EmailMessage.direction == "in").order_by(EmailMessage.id.desc())).first()
    assert e.waiver_id is None and W(db, w).status == WaiverStatus.DRAFT
    monkeypatch.setattr(inbound, "newest_unsent", real)
    assert inbound.link_unsent_copies(db) == 1
    db.commit()
    assert W(db, w).status == WaiverStatus.RECEIVED and db.get(EmailMessage, e.id).waiver_id == w.id
    assert inbound.link_unsent_copies(db) == 0
