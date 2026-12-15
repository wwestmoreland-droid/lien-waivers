"""Every signed file in an email is filed where it belongs, new email chains are caught,
follow-ups never ask for what already came in, and suggested answers solve the problem."""
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.db.models import EmailMessage, Project, ReviewItem, Subcontract, Waiver
from app.mail import answer, inbound, outbound, reminders, verify
from app.mail.provider import InAttachment
from app.waivers import service as waivers
from app.waivers.types import WaiverStatus, WaiverType
from tests.fixtures.sheets import OTHER_NAME, OTHER_PROJECT, PROJECT_NAME
from tests.test_answers import FakeClaude
from tests.test_email_e2e import PDF, mail, request_email, send_request  # noqa: F401


def W(db, w):
    db.expire_all()
    return db.get(Waiver, w.id)


def asked(db, kind):
    return db.scalar(select(ReviewItem).where(ReviewItem.kind == kind))


def second_job(mail, w1, amount="5000", through=date(2026, 11, 15)):
    """Delta on a second tracked job, with a waiver sent there too."""
    db = mail.db
    other = db.scalar(select(Project).where(Project.number == OTHER_PROJECT))
    other.is_tracked = True
    sc = Subcontract(source_row_id=-77, vendor_id=w1.subcontract.vendor_id, project_id=other.id,
                     contractor_name_raw=w1.subcontract.vendor.name)
    db.add(sc)
    db.flush()
    w2 = waivers.create_manual_waiver(db, sc, WaiverType.UNCONDITIONAL_PARTIAL, Decimal(amount), through, "ap",
                                      invoice_no="88", paid_date=through)
    db.commit()
    assert outbound.send(db, request_email(db, w2), "ap")
    db.commit()
    return w2


def same_job(mail, w1, amount="5000", through=date(2026, 11, 15), send=True):
    db = mail.db
    w2 = waivers.create_manual_waiver(db, w1.subcontract, WaiverType.UNCONDITIONAL_PARTIAL, Decimal(amount), through,
                                      "ap", invoice_no="77", paid_date=through)
    db.commit()
    if send:
        assert outbound.send(db, request_email(db, w2), "ap")
        db.commit()
    return w2


def reads_as(monkeypatch, by_name: dict):
    """The automatic check, reading each file as the values given for its name."""
    def fake(w, att, client=None):
        f = {"is_lien_waiver": True, "appears_signed": True, "notary_completed": True, "waiver_type": "unknown",
             "amount": None, "through_date": None, "project_name_on_form": None, "project_matches": True,
             "signer_company": "Delta Fire Systems", "is_supplier_waiver": False, "upright_turn": "0",
             "issues": [], "summary": ""} | by_name[att.filename]
        problems = verify.compare(w, f)
        return {"status": "issues" if problems else "looks_good", "problems": problems, "found": f,
                "attachment_id": att.id, "filename": att.filename}
    monkeypatch.setattr(verify, "verify", fake)


def files(*names):
    return [InAttachment(n, "application/pdf", PDF + n.encode()) for n in names]


# ---------------------------------------------------------------- more than one file

def test_two_signed_waivers_in_one_email_are_both_filed(mail, monkeypatch):
    db = mail.db
    w1, e1 = send_request(mail)
    w2 = same_job(mail, w1)
    reads_as(monkeypatch, {"older.pdf": {"amount": f"{w1.amount}", "through_date": w1.through_date.isoformat(),
                                         "waiver_type": "unconditional_partial"},
                           "newer.pdf": {"amount": "5000.00", "through_date": "2026-11-15",
                                         "waiver_type": "unconditional_partial"}})
    mail.box.deliver(from_addr="ap@deltafire.com", subject="Re: " + e1.subject, thread_id=e1.provider_thread_id,
                     in_reply_to=e1.rfc_message_id, attachments=files("newer.pdf", "older.pdf"))
    inbound.poll_all(db)
    a, b = W(db, w1), W(db, w2)
    assert a.status == WaiverStatus.RECEIVED and b.status == WaiverStatus.RECEIVED
    assert a.verification["filename"] == "older.pdf" and b.verification["filename"] == "newer.pdf"
    assert a.verification["status"] == "looks_good" and b.verification["status"] == "looks_good"
    assert asked(db, "extra_files") is None


def test_a_file_nothing_fits_goes_to_review_or_becomes_a_question(mail, monkeypatch):
    """A file that matches nothing goes to the waiver the email is about, flagged by the check;
    once that one has its file, any more become a Quick question instead of being dropped."""
    db = mail.db
    w1, e1 = send_request(mail)
    w2 = same_job(mail, w1)
    reads_as(monkeypatch, {"a.pdf": {"amount": f"{w1.amount}", "through_date": w1.through_date.isoformat()},
                           "b.pdf": {"amount": "999.00", "through_date": "2025-01-01"},
                           "c.pdf": {"amount": "123.00", "through_date": "2025-02-01"}})
    mail.box.deliver(from_addr="ap@deltafire.com", subject="Re: " + e1.subject, thread_id=e1.provider_thread_id,
                     in_reply_to=e1.rfc_message_id, attachments=files("a.pdf", "b.pdf", "c.pdf"))
    inbound.poll_all(db)
    assert W(db, w1).verification["filename"] == "a.pdf"
    b = W(db, w2)
    assert b.verification["filename"] == "b.pdf" and "check it before accepting" in b.verification["note"]
    q = asked(db, "extra_files")
    assert q is not None and "c.pdf" in q.message


def test_an_invoice_sent_with_the_waiver_is_left_alone(mail, monkeypatch):
    db = mail.db
    w1, e1 = send_request(mail)
    reads_as(monkeypatch, {"waiver.pdf": {"amount": f"{w1.amount}"}, "invoice.pdf": {"is_lien_waiver": False}})
    mail.box.deliver(from_addr="ap@deltafire.com", subject="Re: " + e1.subject, thread_id=e1.provider_thread_id,
                     in_reply_to=e1.rfc_message_id, attachments=files("invoice.pdf", "waiver.pdf"))
    inbound.poll_all(db)
    w = W(db, w1)
    assert w.status == WaiverStatus.RECEIVED and w.verification["filename"] == "waiver.pdf"
    assert asked(db, "extra_files") is None


# ---------------------------------------------------------------- new email chains

def test_new_email_naming_the_job_is_filed_there(mail):
    db = mail.db
    w1, _ = send_request(mail)
    w2 = second_job(mail, w1)
    mail.box.deliver(from_addr="ap@deltafire.com", subject="Kids Dental lien waiver", attachments=files("s.pdf"))
    inbound.poll_all(db)
    assert W(db, w2).status == WaiverStatus.RECEIVED and W(db, w1).status == WaiverStatus.SENT
    e = db.scalar(select(EmailMessage).where(EmailMessage.direction == "in"))
    assert e.match_method == "sender-job"


def test_new_email_for_two_jobs_files_each_by_reading_it(mail, monkeypatch):
    db = mail.db
    w1, _ = send_request(mail)
    w2 = second_job(mail, w1)
    reads_as(monkeypatch, {"one.pdf": {"amount": f"{w1.amount}", "project_name_on_form": PROJECT_NAME},
                           "two.pdf": {"amount": "5000.00", "project_name_on_form": OTHER_NAME}})
    mail.box.deliver(from_addr="ap@deltafire.com", subject="Signed waivers", attachments=files("two.pdf", "one.pdf"))
    inbound.poll_all(db)
    a, b = W(db, w1), W(db, w2)
    assert a.status == WaiverStatus.RECEIVED and a.verification["filename"] == "one.pdf"
    assert b.status == WaiverStatus.RECEIVED and b.verification["filename"] == "two.pdf"
    assert b.verification["found"]["project_matches"] is True


def test_new_email_that_cant_be_placed_is_never_silent(mail):
    db = mail.db
    w1, _ = send_request(mail)
    w2 = second_job(mail, w1)
    mail.box.deliver(from_addr="ap@deltafire.com", subject="Signed", attachments=files("scan.pdf"))
    inbound.poll_all(db)
    assert W(db, w1).status == WaiverStatus.SENT and W(db, w2).status == WaiverStatus.SENT  # no guessing
    assert asked(db, "unmatched_copy") is not None


# ---------------------------------------------------------------- follow-ups

def follow_ups(db, status=None):
    q = select(EmailMessage).where(EmailMessage.kind == "follow_up").order_by(EmailMessage.id)
    if status:
        q = q.where(EmailMessage.status == status)
    return db.scalars(q).all()


def test_follow_up_waiting_to_go_out_drops_what_came_in(mail, monkeypatch):
    db = mail.db
    w1, e1 = send_request(mail)
    w2 = same_job(mail, w1)
    for w in (w1, w2):
        db.get(Waiver, w.id).sent_at = datetime(2026, 10, 1, 15, tzinfo=timezone.utc)
    db.commit()
    reminders.run(db, date(2026, 10, 8))
    [f] = follow_ups(db, "draft")
    assert len(f.attachments) == 2
    # w1's signed copy comes in while the follow-up waits in Ready to send.
    reads_as(monkeypatch, {"signed.pdf": {"amount": f"{w1.amount}", "through_date": w1.through_date.isoformat()}})
    mail.box.deliver(from_addr="ap@deltafire.com", subject="Re: " + e1.subject, thread_id=e1.provider_thread_id,
                     in_reply_to=e1.rfc_message_id, attachments=files("signed.pdf"))
    inbound.poll_all(db)
    db.expire_all()
    assert db.get(EmailMessage, f.id).status == "discarded"
    [g] = follow_ups(db, "draft")
    assert len(g.attachments) == 1 and "$5,000.00" in g.body_text and f"{w1.amount:,.2f}" not in g.body_text
    # Then w2's comes in some other way (filed by hand): sending the follow-up is stopped.
    w2 = W(db, w2)
    waivers.accept_by_hand(db, w2, "ap", "w2.pdf", PDF + b"w2")
    db.commit()
    assert outbound.send(db, g, "ap") is False
    db.commit()
    assert db.get(EmailMessage, g.id).status == "discarded" and "has come in" in g.error
    assert follow_ups(db, "draft") == [] and follow_ups(db, "sent") == []


def test_no_follow_up_for_a_waiver_a_newer_signed_one_covers(mail):
    db = mail.db
    w1, e1 = send_request(mail)
    w2 = same_job(mail, w1, through=date(2026, 11, 30))
    db.get(Waiver, w1.id).sent_at = datetime(2026, 10, 1, 15, tzinfo=timezone.utc)
    db.commit()
    waivers.mark_received(db, W(db, w2), "ap", "newer.pdf", PDF + b"newer")  # through Nov 30, covers w1
    db.commit()
    assert reminders.covered_by_newer(db, W(db, w1)).id == w2.id
    assert reminders.run(db, date(2026, 10, 8))["follow_up"] == 0


# ---------------------------------------------------------------- suggested answers

@pytest.fixture
def claude(monkeypatch):
    fake = FakeClaude(reply="Here's the waiver again. Please sign, notarize and reply with it.")
    fake.out |= {"attach_waiver": True, "send_waivers_to": None}
    monkeypatch.setattr(answer, "get_client", lambda: fake)
    return fake


def reply(mail, e, body):
    mail.box.deliver(from_addr="ap@deltafire.com", from_name="Dana AP", subject="Re: " + e.subject,
                     thread_id=e.provider_thread_id, in_reply_to=e.rfc_message_id, body=body)
    inbound.poll_all(mail.db)


def test_answer_resends_the_waiver(mail, claude):
    db = mail.db
    w, e = send_request(mail)
    reply(mail, e, "I can't find the waiver, can you send it again?")
    a = db.scalar(select(EmailMessage).where(EmailMessage.kind == "answer"))
    assert [x.filename for x in a.attachments] and str(w.id) in a.attachments[0].filename
    prompt = claude.prompts[0]
    assert "never say our team is checking" in prompt and "attach_waiver" in prompt


def test_answer_updates_where_waivers_go_once_sent(mail, claude):
    db = mail.db
    claude.out |= {"attach_waiver": False, "send_waivers_to": "billing@deltafire.com",
                   "reply": "We'll send future waivers to billing@deltafire.com."}
    w, e = send_request(mail)
    reply(mail, e, "Please send lien waivers to billing@deltafire.com going forward.")
    a = db.scalar(select(EmailMessage).where(EmailMessage.kind == "answer"))
    assert "billing@deltafire.com" in a.to_addrs
    assert W(db, w).subcontract.vendor.waiver_email != "billing@deltafire.com"  # not until it's sent
    assert outbound.send(db, a, "ap")
    db.commit()
    assert W(db, w).subcontract.vendor.waiver_email == "billing@deltafire.com"


def test_an_address_not_in_their_email_is_ignored(mail, claude):
    db = mail.db
    claude.out |= {"attach_waiver": False, "send_waivers_to": "someone@else.com"}
    w, e = send_request(mail)
    reply(mail, e, "Who do I send this to?")
    a = db.scalar(select(EmailMessage).where(EmailMessage.kind == "answer"))
    assert "someone@else.com" not in a.to_addrs
