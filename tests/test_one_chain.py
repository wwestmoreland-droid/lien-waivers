"""One email thread per sub and job ("Job – Sub – Lien Waivers"), one combined follow-up for
everything still owed, and supplier waivers through the sub's latest through date."""
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import select

from app.db.models import EmailMessage, Supplier, Waiver
from app.mail import inbound, outbound, reminders
from app.mail.provider import InAttachment
from app.waivers import service as waivers
from app.waivers.types import WaiverStatus, WaiverType
from tests.test_email_e2e import PDF, mail, pay, request_email, send_request  # noqa: F401


def follow_ups(db):
    return db.scalars(select(EmailMessage).where(EmailMessage.kind == "follow_up").order_by(EmailMessage.id)).all()


def sign_and_return(mail, w, e, data=PDF):
    mail.box.deliver(from_addr="ap@deltafire.com", from_name="Dana AP", subject="Re: " + e.subject,
                     thread_id=e.provider_thread_id, in_reply_to=e.rfc_message_id,
                     attachments=[InAttachment("signed.pdf", "application/pdf", data)])
    inbound.poll_all(mail.db)
    mail.db.expire_all()
    return mail.db.get(Waiver, w.id)


def test_the_first_request_names_the_thread(mail):
    w, e = send_request(mail)
    assert e.subject == outbound.chain_subject(w.subcontract)
    assert e.subject.endswith("– Delta Fire Protection – Lien Waivers") or e.subject.endswith("– Lien Waivers")


def test_the_next_request_replies_on_the_same_thread(mail):
    db = mail.db
    w1, e1 = send_request(mail)
    w2 = waivers.create_manual_waiver(db, w1.subcontract, WaiverType.UNCONDITIONAL_PARTIAL, Decimal("5000"),
                                      date(2026, 11, 15), "ap", invoice_no="77", paid_date=date(2026, 11, 20))
    db.commit()
    e2 = request_email(db, w2)
    assert e2.provider_thread_id == e1.provider_thread_id and e2.in_reply_to == e1.rfc_message_id
    assert e2.subject == "Re: " + e1.subject and e2.waiver_id == w2.id and e2.attachments
    assert "ap@deltafire.com" in e2.to_addrs


def test_one_follow_up_covers_every_waiver_still_owed(mail):
    db = mail.db
    w1, e1 = send_request(mail)
    w2 = waivers.create_manual_waiver(db, w1.subcontract, WaiverType.UNCONDITIONAL_PARTIAL, Decimal("5000"),
                                      date(2026, 9, 15), "ap", invoice_no="77", paid_date=date(2026, 9, 20))
    db.commit()
    outbound.send(db, request_email(db, w2), "ap")
    for w in (w1, w2):
        w.sent_at = datetime(2026, 10, 1, 15, tzinfo=timezone.utc)
    db.commit()
    reminders.run(db, date(2026, 10, 8))
    [f] = follow_ups(db)
    assert f.provider_thread_id == e1.provider_thread_id
    assert "$5,000.00" in f.body_text and f.body_text.count("\n- ") == 2
    assert len(f.attachments) == 2
    outbound.send(db, f, "ap")
    db.commit()
    db.expire_all()
    assert db.get(Waiver, w1.id).reminder_count == 1 and db.get(Waiver, w2.id).reminder_count == 1


def test_the_chain_follows_the_newest_message(mail):
    """A reply from the sub is the newest message on the chain: the next email answers it."""
    db = mail.db
    w, e = send_request(mail)
    w = sign_and_return(mail, w, e)
    reply = db.scalar(select(EmailMessage).where(EmailMessage.direction == "in"))
    chain = outbound.chain_message(db, w.subcontract, e.mailbox)
    assert chain.id == reply.id
    correction = waivers.reject_and_reply(db, w, "ap", "the notary section is blank")
    db.commit()
    assert correction.provider_thread_id == e.provider_thread_id


def test_supplier_follow_up_asks_through_the_subs_date(mail):
    db = mail.db
    w, e = send_request(mail)
    sc = w.subcontract
    sc.track_suppliers = True
    db.add(Supplier(subcontract_id=sc.id, name="ABC Supply", email="ar@abcsupply.com"))
    db.commit()
    w = sign_and_return(mail, w, e)
    w.received_at = datetime(2026, 10, 1, 15, tzinfo=timezone.utc)
    db.commit()
    s, gone = reminders.supplier_gap(db, sc)
    assert s.id == w.id and [x.name for x in gone] == ["ABC Supply"]
    reminders.run(db, date(2026, 10, 8))
    [f] = follow_ups(db)
    through = f"{w.through_date:%b} {w.through_date.day}, {w.through_date:%Y}"
    assert "Signed lien waivers from your suppliers through " + through in f.body_text
    assert "ABC Supply" in f.body_text and f.provider_thread_id == e.provider_thread_id
    assert "ar@abcsupply.com" not in f.to_addrs + f.cc_addrs  # never the supplier directly
    outbound.send(db, f, "ap")
    db.commit()
    assert reminders.run(db, date(2026, 10, 9))["follow_up"] == 0  # next one on day 10
    # A supplier partial through the sub's date settles it.
    sup = db.scalar(select(Supplier))
    db.add(Waiver(payable_id=w.payable_id, subcontract_id=sc.id, supplier_id=sup.id, type=w.type, through_date=w.through_date,
                  status=WaiverStatus.ACCEPTED.value, signed_pdf_path="x.pdf",
                  received_at=datetime(2026, 10, 9, tzinfo=timezone.utc)))
    db.commit()
    assert reminders.supplier_gap(db, sc) is None


def test_no_supplier_follow_up_when_suppliers_arent_tracked(mail):
    db = mail.db
    w, e = send_request(mail)
    sc = w.subcontract
    sc.track_suppliers = False
    db.add(Supplier(subcontract_id=sc.id, name="ABC Supply"))
    db.commit()
    sign_and_return(mail, w, e)
    assert reminders.supplier_gap(db, sc) is None
