"""Daily follow-ups (8:00 AM Central, weekdays only). By default: day 7 and day 10 to the sub,
day 13 the last one, copying the sub's other contacts (checks are mailed, so subs get time to
receive them). The days are set on Settings > Email; anything due on a weekend goes out Monday.

Each sub gets ONE follow-up per job, on their one thread for that job ("Job – Sub – Lien
Waivers"): every waiver still owed (with the PDFs attached again), and, when their supplier
tracking is on, their suppliers' waivers through the date of the sub's last signed waiver.
Like every other email, it waits in Ready to send unless follow-ups are set to auto-send.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import EmailMessage, Project, Subcontract, Waiver
from app.mail import outbound
from app.services.settings_store import get_setting
from app.waivers.types import WaiverStatus, WaiverType



def _local_date(dt: datetime) -> date:
    tz = ZoneInfo(get_settings().timezone)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz).date()


def _pending(db: Session, w: Waiver, kind: str, since: datetime | None = None) -> bool:
    q = select(EmailMessage.id).where(EmailMessage.waiver_id == w.id, EmailMessage.kind == kind,
                                      EmailMessage.status.in_(("draft", "queued", "sent")))
    if since is not None:
        q = q.where(EmailMessage.created_at >= since)
    return db.scalar(q.limit(1)) is not None


def _clock_start(db: Session, w: Waiver) -> datetime:
    """Reminders count from the request, or, after a copy is sent back, from the send-back."""
    from app.db.models import WaiverEvent
    if w.status == WaiverStatus.REJECTED:
        ev = db.scalar(select(WaiverEvent).where(WaiverEvent.waiver_id == w.id, WaiverEvent.action == "rejected")
                       .order_by(WaiverEvent.id.desc()))
        if ev is not None:
            return ev.at
    return w.sent_at


def _retire_internal_escalations(db: Session) -> None:
    """Unsent escalations from before they went to the sub (addressed to our own PM) are
    discarded, so the new last follow-up is drafted in their place."""
    ours = "@" + get_settings().allowed_domain
    for e in db.scalars(select(EmailMessage).where(EmailMessage.kind == "escalation",
                                                   EmailMessage.status.in_(("draft", "queued", "failed")))):
        if e.to_addrs and all(a.lower().endswith(ours) for a in e.to_addrs):
            e.status = "discarded"
            outbound.log_email(db, e, "system:reminders", "discarded",
                               reason="escalations now go to the sub's other contacts")


STAGES = ("reminder_1", "reminder_2", "escalation")
LEGACY_KINDS = ("reminder_1", "reminder_2", "escalation")


def _due_stage(db: Session, w: Waiver, today: date, reminder_days: list[int], escalation_day: int) -> str | None:
    """The follow-up a waiver is due for today, if any: the latest one that's come due."""
    age = (today - _local_date(_clock_start(db, w))).days
    if age >= escalation_day and not w.escalated_at:
        return "escalation"
    done = w.reminder_count or 0  # reset to 0 when a copy is sent back
    due = [n for n, day in enumerate(reminder_days, start=1) if age >= day]
    if due and due[-1] > done:
        return f"reminder_{due[-1]}"
    return None


def _supplier_has(db: Session, sc: Subcontract, supplier_id: int, sub_waiver: Waiver) -> bool:
    """A signed waiver from this supplier that covers the sub's: any final for a final, else a
    final or a partial through at least the sub's date."""
    final = WaiverType(sub_waiver.type).is_final
    for x in db.scalars(select(Waiver).where(Waiver.subcontract_id == sc.id, Waiver.supplier_id == supplier_id,
                                             Waiver.status.in_((WaiverStatus.RECEIVED.value, WaiverStatus.ACCEPTED.value)))):
        if WaiverType(x.type).is_final:
            return True
        if not final and (sub_waiver.through_date is None or (x.through_date and x.through_date >= sub_waiver.through_date)):
            return True
    return False


def supplier_gap(db: Session, sc: Subcontract, today: date | None = None,
                 reminder_days: list[int] | None = None) -> tuple[Waiver, list] | None:
    """(the sub's latest signed waiver, its suppliers with no waiver through the same date),
    when a follow-up for them is due (on the reminder days, counted from when the sub's came in).
    With today None, whatever is missing, due or not."""
    from app.db.models import WaiverEvent
    from app.suppliers import service as suppliers
    sups = suppliers.active(db, sc)
    if not sups:
        return None
    s = db.scalars(select(Waiver).where(
        Waiver.subcontract_id == sc.id, Waiver.supplier_id.is_(None), Waiver.signed_pdf_path.is_not(None),
        Waiver.status.in_((WaiverStatus.RECEIVED.value, WaiverStatus.ACCEPTED.value)))
        .order_by(Waiver.received_at.desc().nulls_last(), Waiver.id.desc())).first()
    if s is None or not s.received_at:
        return None
    gone = [x for x in sups if not _supplier_has(db, sc, x.id, s)]
    if not gone:
        return None
    if today is None:
        return s, gone
    age = (today - _local_date(s.received_at)).days
    asked = db.scalar(select(func.count(WaiverEvent.id)).where(WaiverEvent.waiver_id == s.id,
                                                               WaiverEvent.action == "supplier_followup")) or 0
    if len([d for d in reminder_days if age >= d]) > asked:
        return s, gone
    return None


def covered_by_newer(db: Session, w: Waiver) -> Waiver | None:
    """A newer signed waiver from the sub that already covers this one: an unconditional final,
    or an unconditional partial through the same date or later (partials are for the total
    paid to date). Then there's nothing to follow up on for this one."""
    t = WaiverType(w.type)
    for x in db.scalars(select(Waiver).where(
            Waiver.subcontract_id == w.subcontract_id, Waiver.supplier_id.is_(None), Waiver.id != w.id,
            Waiver.signed_pdf_path.is_not(None),
            Waiver.status.in_((WaiverStatus.RECEIVED.value, WaiverStatus.ACCEPTED.value)))):
        xt = WaiverType(x.type)
        if xt == WaiverType.UNCONDITIONAL_FINAL:
            return x
        if xt == WaiverType.UNCONDITIONAL_PARTIAL and not t.is_final and x.through_date and w.through_date \
                and x.through_date >= w.through_date:
            return x
    return None


def still_owed(db: Session, w: Waiver) -> bool:
    return w.status in (WaiverStatus.SENT, WaiverStatus.REJECTED) and covered_by_newer(db, w) is None


def _covers(db: Session, e: EmailMessage) -> dict:
    from app.db.models import EmailEvent
    ev = db.scalar(select(EmailEvent).where(EmailEvent.email_id == e.id, EmailEvent.action == "covers")
                   .order_by(EmailEvent.id.desc()))
    return (ev.details or {}) if ev else {}


def refresh(db: Session, e: EmailMessage, actor: str = "system:reminders") -> EmailMessage | None:
    """A follow-up waiting to go out, checked against what's come in since it was drafted. Still
    right: returned as is. Something it asks for came in: replaced by one asking only for what's
    still owed (returned), or discarded when nothing is (None)."""
    d = _covers(db, e)
    items = [(db.get(Waiver, i.get("waiver_id")), i.get("stage")) for i in d.get("waivers") or []]
    keep = [(w, st) for w, st in items if w is not None and still_owed(db, w)]
    sup, had_sup = None, d.get("supplier_for")
    if had_sup:
        s = db.get(Waiver, had_sup)
        g = supplier_gap(db, s.subcontract) if s is not None else None
        sup = g if g is not None and g[0].id == s.id else None
    same_sup = (sup[1] and sorted(x.id for x in sup[1]) == sorted(d.get("suppliers") or [])) if sup else not had_sup
    if len(keep) == len(items) and same_sup:
        return e
    e.status = "discarded"
    outbound.log_email(db, e, actor, "discarded", reason="something it asked for came in")
    if not keep and sup is None:
        return None
    sc = (keep[0][0] if keep else sup[0]).subcontract
    return draft_follow_up(db, sc, keep, sup, actor)


def refresh_pending(db: Session, actor: str = "system:reminders") -> int:
    """Every follow-up waiting in Ready to send, brought up to date. Returns how many changed."""
    n = 0
    for e in db.scalars(select(EmailMessage).where(EmailMessage.kind == "follow_up",
                                                   EmailMessage.status.in_(("draft", "queued", "failed")))).all():
        n += refresh(db, e, actor) is not e
    return n


def _pending_follow_up(db: Session, sc: Subcontract) -> bool:
    return db.scalar(select(EmailMessage.id).join(Waiver, EmailMessage.waiver_id == Waiver.id).where(
        Waiver.subcontract_id == sc.id, EmailMessage.kind == "follow_up",
        EmailMessage.status.in_(("draft", "queued", "failed"))).limit(1)) is not None


def _retire_legacy_drafts(db: Session) -> None:
    """Unsent one-waiver reminders from before follow-ups were combined: replaced by the combined one."""
    for e in db.scalars(select(EmailMessage).where(EmailMessage.kind.in_(LEGACY_KINDS),
                                                   EmailMessage.status.in_(("draft", "queued", "failed")))):
        e.status = "discarded"
        outbound.log_email(db, e, "system:reminders", "discarded", reason="replaced by one combined follow-up")


def _short_date(d) -> str:
    return f"{d:%b} {d.day}, {d:%Y}" if d else ""


def draft_follow_up(db: Session, sc: Subcontract, items: list[tuple[Waiver, str]],
                    supplier: tuple[Waiver, list] | None, actor: str = "system:reminders") -> EmailMessage:
    """One email to the sub on their thread for this job, listing every waiver still owed (with
    the PDFs attached again) and their suppliers' waivers through the date of their last signed one."""
    from app.mail import templates
    lines = []
    for w, stage in items:
        t = WaiverType(w.type)
        what = f"{t.label.lower()} lien waiver"
        amount = f" for ${w.amount:,.2f}" if w.amount is not None else ""
        through = f", through {_short_date(w.through_date)}" if w.through_date and not t.is_final else ""
        if w.status == WaiverStatus.REJECTED:
            lines.append(f"- A corrected copy of your {what}{amount}{through}.")
        else:
            asked = _short_date(_local_date(w.sent_at)) if w.sent_at else ""
            lines.append(f"- Your signed {what}{amount}{through}" + (f", which we sent on {asked}." if asked else "."))
    if supplier is not None:
        s, gone = supplier
        when = f" through {_short_date(s.through_date)}" if s.through_date and not WaiverType(s.type).is_final else ""
        kind = "final lien waivers" if WaiverType(s.type).is_final else "lien waivers"
        lines.append(f"- Signed {kind} from your suppliers{when}: {', '.join(x.name for x in gone)}. "
                     "We'll need them before we can release your next payment.")
    primary = max(items, key=lambda i: STAGES.index(i[1]))[0] if items else supplier[0]
    mb = mailboxes_sender(db, sc)
    values = outbound.merge_values(db, primary, mb) | {
        "items": "\n".join(lines), "attached": bool(items), "vendor": sc.vendor.name,
        "copied": any(stage == "escalation" for _, stage in items)}
    body = templates.render(db, "follow_up", values).body
    e = outbound.draft_on_chain(db, primary, "follow_up", body, actor=actor)
    if items:
        outbound.attach_waiver_pdfs(db, e, [w for w, _ in items])
    if values["copied"]:
        have = {a.lower() for a in (e.to_addrs or []) + (e.cc_addrs or [])}
        e.cc_addrs = list(e.cc_addrs or []) + [a for a in outbound.sub_other_contacts(db, primary) if a.lower() not in have]
    details = {"waivers": [{"waiver_id": w.id, "stage": stage} for w, stage in items]}
    if supplier is not None:
        details |= {"supplier_for": supplier[0].id, "suppliers": [x.id for x in supplier[1]],
                    "supplier_through": supplier[0].through_date.isoformat() if supplier[0].through_date else None}
    outbound.log_email(db, e, actor, "covers", **details)
    return e


def mailboxes_sender(db: Session, sc: Subcontract):
    from app.mail import mailboxes
    return mailboxes.sender_for_project(db, sc.project)


def run(db: Session, today: date | None = None) -> dict:
    """Once a weekday: for each sub and job, one follow-up covering everything that's due."""
    today = today or datetime.now(ZoneInfo(get_settings().timezone)).date()
    stats = {"follow_up": 0, "reminder_1": 0, "reminder_2": 0, "escalation": 0, "supplier_followups": 0,
             "supplier_list_reminder": 0}
    if today.weekday() >= 5:  # Saturday or Sunday
        return stats
    reminder_days = sorted(int(d) for d in get_setting(db, "reminder_days"))[:2]
    escalation_day = int(get_setting(db, "escalation_day"))
    _retire_internal_escalations(db)
    _retire_legacy_drafts(db)
    refresh_pending(db)
    due: dict[int, list[tuple[Waiver, str]]] = {}
    for w in db.scalars(select(Waiver).join(Subcontract).join(Project).where(
            Project.is_tracked.is_(True), Waiver.status.in_((WaiverStatus.SENT.value, WaiverStatus.REJECTED.value)),
            Waiver.sent_at.is_not(None), Waiver.supplier_id.is_(None)).order_by(Waiver.id)):
        if covered_by_newer(db, w) is not None:
            continue  # a newer signed waiver already covers it
        stage = _due_stage(db, w, today, reminder_days, escalation_day)
        if stage:
            due.setdefault(w.subcontract_id, []).append((w, stage))
    from app.suppliers.service import tracked_sql
    gaps = {}
    for sc in db.scalars(select(Subcontract).join(Project).where(Project.is_tracked.is_(True), tracked_sql())):
        g = supplier_gap(db, sc, today, reminder_days)
        if g is not None:
            gaps[sc.id] = g
    for sc_id in sorted(set(due) | set(gaps)):
        sc = db.get(Subcontract, sc_id)
        if _pending_follow_up(db, sc):
            continue  # one is already waiting in Ready to send
        items = due.get(sc_id, [])
        e = draft_follow_up(db, sc, items, gaps.get(sc_id))
        outbound.maybe_auto_send(db, e)
        stats["follow_up"] += 1
        for _, stage in items:
            stats[stage] += 1
        stats["supplier_followups"] += sc_id in gaps
    stats["supplier_list_reminder"] = _supplier_list_reminders(db, today, reminder_days)
    db.flush()
    return stats


def _supplier_list_reminders(db: Session, today: date, reminder_days: list[int]) -> int:
    """Same schedule for a supplier list that hasn't come back: a reminder in the request's thread."""
    from decimal import Decimal

    from app.mail import templates
    from app.suppliers.service import tracked_sql

    n = 0
    for sc in db.scalars(select(Subcontract).join(Project).where(
            Project.is_tracked.is_(True), tracked_sql(),
            Subcontract.supplier_list_status == "requested")):
        root = db.scalar(select(EmailMessage).where(EmailMessage.token == f"SD-{sc.id}", EmailMessage.kind == "supplier_list",
                                                    EmailMessage.status == "sent").order_by(EmailMessage.id))
        if root is None or not root.sent_at:
            continue
        age = (today - _local_date(root.sent_at)).days
        done = sc.supplier_list_reminders or 0
        due = [d for d in reminder_days if age >= d]
        pending = db.scalar(select(EmailMessage.id).where(EmailMessage.token == f"SD-{sc.id}",
                                                          EmailMessage.kind == "supplier_list_reminder",
                                                          EmailMessage.status.in_(("draft", "queued"))))
        if len(due) > done and not pending:
            values = {"first_name": templates.first_name(sc.billing_name), "project_name": sc.project.name or sc.project.number,
                      "supplier_min": f"${Decimal(str(get_setting(db, 'supplier_min'))):,.0f}"}
            e = outbound.draft_reply(db, root, "supplier_list_reminder", values=values, everyone=True)
            outbound.maybe_auto_send(db, e)
            n += 1
    return n
