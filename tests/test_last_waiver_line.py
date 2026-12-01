"""Each waiver email in Ready to send says what the sub last sent back signed."""
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.models import Waiver
from app.main import create_app
from app.services import today
from app.waivers import service as waivers
from tests.test_email_e2e import PDF, mail, pay, request_email  # noqa: F401


def row_for(db, w):
    return next(t for t in today.ready_to_send(db) if t.waiver is not None and t.waiver.id == w.id)


def test_no_waiver_back_yet(mail):
    db = mail.db
    w = pay(mail)
    assert row_for(db, w).last_back == "No signed waiver back from them on this job yet."


def test_shows_the_last_signed_one_and_flags_less(mail):
    db = mail.db
    w = pay(mail)
    from datetime import date
    old = waivers.create_manual_waiver(db, w.subcontract, waivers.WaiverType.UNCONDITIONAL_PARTIAL, Decimal("40000"),
                                       date(2026, 10, 1), "ap", invoice_no="A1", paid_date=date(2026, 10, 2))
    waivers.accept_by_hand(db, old, "ap", "signed.pdf", PDF)
    db.commit()
    t = row_for(db, db.get(Waiver, w.id))
    assert t.last_back.startswith("Last waiver back: Unconditional partial, $40,000.00, through 10/1 (received ")
    assert "accepted" in t.last_back and t.lower  # this request is for less than they already signed
    with TestClient(create_app()) as c:
        page = c.get("/").text
    assert "Last waiver back: Unconditional partial, $40,000.00" in page and "This one is for less." in page
