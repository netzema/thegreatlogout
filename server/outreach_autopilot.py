"""Unattended review of outreach drafts with explicit delivery activation."""

import os

from server import admin_db as storage
from server import contact_research, draft_rewrite, opportunity_quality as quality
from server import outreach, outreach_delivery, preparation
from server.contact_history import valid_address


def enabled():
    return (
        os.getenv("OUTREACH_AUTONOMOUS_SEND_ENABLED") == "1"
        and outreach_delivery.available()
    )


def discard(did, reason):
    """Remove an unsent proposal, retaining its source identity for deduplication."""
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        draft = db.execute("SELECT * FROM drafts WHERE id=?", (did,)).fetchone()
        if not draft or draft["status"] == "sent":
            return False
        outreach_delivery.assert_editable(db, did)
        if db.execute(
            "SELECT 1 FROM messages WHERE draft_id=? UNION "
            "SELECT 1 FROM outreach_deliveries WHERE draft_id=?",
            (did, did),
        ).fetchone():
            return False
        db.execute("DELETE FROM reviews WHERE draft_id=?", (did,))
        db.execute("DELETE FROM draft_revisions WHERE draft_id=?", (did,))
        db.execute("DELETE FROM drafts WHERE id=?", (did,))
        if draft["opportunity_id"]:
            db.execute(
                "UPDATE opportunities SET status='dismissed',preparation_state='reviewed',"
                "preparation_note=?,preparation_draft_id=NULL WHERE id=?",
                (reason, draft["opportunity_id"]),
            )
            db.execute(
                "UPDATE automation_jobs SET status='done',result=?,finished_at=? "
                "WHERE opportunity_id=? AND status IN ('queued','waiting_budget')",
                (reason, storage.now(), draft["opportunity_id"]),
            )
        return True


def _snapshot(did):
    with storage.database() as db:
        row = db.execute(
            "SELECT d.*,c.email,c.permission FROM drafts d JOIN contacts c "
            "ON c.id=d.contact_id WHERE d.id=?", (did,)
        ).fetchone()
        return dict(row) if row else None


def _authorized(db, contact):
    # A reviewed contact or public address does not establish a send basis.
    basis = db.execute(
        "SELECT 1 FROM outreach_send_authorizations WHERE contact_id=? "
        "AND basis IN ('consent','statutory_exception') AND evidence_ref!=''",
        (contact["id"],),
    ).fetchone()
    return bool(basis) and contact["permission"] in {"allowed", "existing"} and outreach.eligible(db, contact["id"])


def _approve(did):
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        draft = db.execute("SELECT * FROM drafts WHERE id=?", (did,)).fetchone()
        if not draft or draft["status"] not in {"draft", "approved"}:
            return None
        outreach_delivery.assert_editable(db, did)
        contact = db.execute(
            "SELECT * FROM contacts WHERE id=?", (draft["contact_id"],)
        ).fetchone()
        if not _authorized(db, contact) or not valid_address(contact["email"]):
            return None
        # Additional recipients need the owner's own review of the whole message.
        if outreach_delivery.stored_cc(draft["cc"]):
            return None
        if preparation.editorial_summary(draft)["unresolved"]:
            return None
        quality.require_draft(db, draft)
        if draft["opportunity_id"]:
            occasion = db.execute(
                "SELECT * FROM opportunities WHERE id=?", (draft["opportunity_id"],)
            ).fetchone()
            if not occasion or occasion["status"] != "open" or not outreach.current_opportunity(
                occasion, max_age=30
            ):
                return None
        if db.execute(
            "SELECT 1 FROM contacts WHERE lower(email)=lower(?) AND id!=? UNION "
            "SELECT 1 FROM contact_addresses WHERE address=? AND contact_id!=?",
            (contact["email"], contact["id"], contact["email"], contact["id"]),
        ).fetchone():
            return None
        if db.execute(
            "SELECT 1 FROM messages WHERE draft_id=? UNION "
            "SELECT 1 FROM outreach_deliveries WHERE draft_id=?",
            (did, did),
        ).fetchone():
            return None
        # Inactive service identity keeps automated decisions distinct from owner review.
        db.execute(
            "INSERT OR IGNORE INTO users(id,email,password_hash,active) "
            "VALUES (0,'automation@invalid.example','',0)"
        )
        if draft["status"] != "approved" or draft["approved_recipient"] != contact["email"]:
            db.execute(
                "UPDATE drafts SET status='approved',approved_recipient=?,review_note=?,"
                "review_at=?,updated_at=?,version=version+1,"
                "editorial_version=CASE WHEN editorial_version=version THEN version+1 "
                "ELSE editorial_version END WHERE id=?",
                (contact["email"], "Automatische Prüfung", storage.now(), storage.now(), did),
            )
            db.execute(
                "INSERT INTO reviews(draft_id,user_id,action,note,created_at) "
                "VALUES (?,0,'auto_approved','Anlass, Text und Adresse automatisch geprüft.',?)",
                (did, storage.now()),
            )
        return db.execute("SELECT version FROM drafts WHERE id=?", (did,)).fetchone()[0]


def process(did):
    """Return a safe status; never retry a claimed or ambiguous SMTP submission."""
    row = _snapshot(did)
    if not row or row["status"] not in {"draft", "approved"}:
        return "skipped"
    with storage.database() as db:
        occasion = (
            db.execute("SELECT * FROM opportunities WHERE id=?", (row["opportunity_id"],)).fetchone()
            if row["opportunity_id"] else None
        )
        if occasion and (occasion["status"] != "open" or not quality.allowed(occasion)):
            discard(did, "Anlass ohne ausreichend belegte Passung verworfen.")
            return "discarded"
        if not outreach.eligible(db, row["contact_id"]):
            return "held"
        if not _authorized(db, db.execute("SELECT * FROM contacts WHERE id=?", (row["contact_id"],)).fetchone()):
            return "permission_needed"
    if not row["email"] and not contact_research.enrich(row["contact_id"]):
        return "address_needed"
    row = _snapshot(did)
    if not row:
        return "skipped"
    if row["status"] == "approved":
        # A new editorial pass must invalidate older approvals.
        with storage.database() as db:
            db.execute(
                "UPDATE drafts SET status='draft',approved_recipient='',review_at=NULL,"
                "version=version+1,updated_at=? WHERE id=? AND status='approved'",
                (storage.now(), did),
            )
        row = _snapshot(did)
    seed = {
        "should_draft": True,
        "subject": row["subject"],
        "body": row["body"],
        "rationale": row["rationale"] or "Bestehenden Entwurf prüfen.",
        "framing": row["framing"],
    }
    verdict = draft_rewrite.rewrite(
        did, candidate=seed, expected_version=row["version"], include_english=True
    )
    if verdict == "no_fit":
        discard(did, "Anschreiben nach Textprüfung verworfen.")
        return "discarded"
    if verdict != "ready":
        return "needs_attention"
    if row["opportunity_id"]:
        tier = quality.assess(row["opportunity_id"])
        if tier != "good":
            discard(did, "Anlass bei erneuter Quellenprüfung verworfen.")
            return "discarded"
    version = _approve(did)
    if version is None:
        return "held"
    return outreach_delivery.send(did, version, 0)


def prune_blocked():
    with storage.database() as db:
        rows = db.execute(
            "SELECT d.id,d.editorial_status,d.editorial_version,d.version,"
            "o.quality_tier,o.status AS opportunity_status FROM drafts d "
            "LEFT JOIN opportunities o ON o.id=d.opportunity_id "
            "WHERE d.status IN ('draft','approved','deferred')"
        ).fetchall()
    removed = 0
    for row in rows:
        blocked = row["quality_tier"] in {"watch", "poor"} or (
            row["quality_tier"] is not None and row["opportunity_status"] != "open"
        )
        no_fit = row["editorial_status"] in {"no_fit", "needs_review"} and row["editorial_version"] == row["version"]
        if blocked or no_fit:
            try:
                removed += int(discard(row["id"], "Gesperrter oder unpassender Entwurf verworfen."))
            except outreach_delivery.DeliveryError:
                continue
    return removed


def main(limit=3):
    if not enabled():
        return {}
    storage.ensure_schema()
    prune_blocked()
    with storage.database() as db:
        ids = [r[0] for r in db.execute(
            "SELECT d.id FROM drafts d JOIN contacts c ON c.id=d.contact_id "
            "WHERE d.status IN ('draft','approved') "
            "AND c.permission IN ('allowed','existing') "
            "AND EXISTS(SELECT 1 FROM outreach_send_authorizations a "
            "WHERE a.contact_id=c.id AND a.evidence_ref!='') ORDER BY d.id LIMIT ?",
            (limit,),
        )]
    counts = {}
    for did in ids:
        try:
            status = process(did)
        except Exception:
            status = "failed"
        counts[status] = counts.get(status, 0) + 1
    with storage.database() as db:
        db.execute(
            "INSERT OR REPLACE INTO job_runs(name,finished_at,status,processed) "
            "VALUES ('outreach_autopilot',?,?,?)",
            (storage.now(), "ok" if "failed" not in counts else "failed", sum(counts.values())),
        )
    return counts


if __name__ == "__main__":
    main()
