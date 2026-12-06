from datetime import timedelta

from server import admin_db, outreach_autopilot, outreach


def test_blocked_drafts_removed_without_touching_sent_history(client):
    with admin_db.database() as db:
        db.execute(
            "INSERT INTO opportunities(contact_id,title,quality_tier,source_key,created_at) "
            "VALUES (1,'Held','watch','source:held',?)",
            (admin_db.now(),),
        )
        db.execute(
            "INSERT INTO drafts(contact_id,opportunity_id,subject,body,created_at,updated_at) "
            "VALUES (1,1,'Held','Unsent',?,?)",
            (admin_db.now(), admin_db.now()),
        )
        db.execute(
            "INSERT INTO drafts(contact_id,subject,body,editorial_status,editorial_version,"
            "created_at,updated_at) VALUES (1,'No fit','Unsent','no_fit',1,?,?)",
            (admin_db.now(), admin_db.now()),
        )
        db.execute(
            "INSERT INTO drafts(contact_id,subject,body,status,created_at,updated_at) "
            "VALUES (1,'Sent','Preserve','sent',?,?)",
            (admin_db.now(), admin_db.now()),
        )
    assert outreach_autopilot.prune_blocked() == 2
    assert outreach_autopilot.prune_blocked() == 0
    with admin_db.database() as db:
        assert db.execute("SELECT count(*) FROM drafts").fetchone()[0] == 1
        assert db.execute("SELECT status FROM drafts").fetchone()[0] == "sent"
        assert db.execute("SELECT status FROM opportunities WHERE id=1").fetchone()[0] == "dismissed"


def test_no_automatic_send_without_contact_basis(client, monkeypatch):
    monkeypatch.setenv("OUTREACH_AUTONOMOUS_SEND_ENABLED", "1")
    monkeypatch.setattr(outreach_autopilot.outreach_delivery, "available", lambda: True)
    monkeypatch.setattr(
        outreach_autopilot.outreach_delivery,
        "send",
        lambda *args: (_ for _ in ()).throw(AssertionError("unexpected SMTP")),
    )
    with admin_db.database() as db:
        db.execute("UPDATE contacts SET email='recipient@example.test',permission='allowed' WHERE id=1")
        db.execute(
            "INSERT INTO drafts(contact_id,subject,body,created_at,updated_at) "
            "VALUES (1,'Campaign','Hello',?,?)",
            (admin_db.now(), admin_db.now()),
        )
    assert outreach_autopilot.main() == {}
    with admin_db.database() as db:
        assert db.execute("SELECT status FROM drafts").fetchone()[0] == "draft"


def test_documented_basis_requires_fresh_source_and_text_checks(client, monkeypatch):
    events = []
    with admin_db.database() as db:
        db.execute("UPDATE contacts SET email='recipient@example.test',permission='allowed' WHERE id=1")
        db.execute(
            "INSERT INTO outreach_send_authorizations(contact_id,basis,evidence_ref,recorded_at) "
            "VALUES (1,'consent','synthetic consent record',?)",
            (admin_db.now(),),
        )
        db.execute(
            "INSERT INTO opportunities(contact_id,title,status,quality_tier,published_at,kind,created_at) "
            "VALUES (1,'Relevant occasion','open','good',?,'publication',?)",
            (str(outreach.today()), admin_db.now()),
        )
        db.execute(
            "INSERT INTO drafts(contact_id,opportunity_id,subject,body,editorial_status,"
            "editorial_version,created_at,updated_at) "
            "VALUES (1,1,'Campaign','Hello','ready',1,?,?)",
            (admin_db.now(), admin_db.now()),
        )
    monkeypatch.setattr(
        outreach_autopilot.draft_rewrite,
        "rewrite",
        lambda *a, **kw: events.append("text") or "ready",
    )
    monkeypatch.setattr(
        outreach_autopilot.quality,
        "assess",
        lambda *a: events.append("source") or "good",
    )
    monkeypatch.setattr(
        outreach_autopilot.outreach_delivery,
        "send",
        lambda *a: events.append("smtp") or "sent",
    )
    assert outreach_autopilot.process(1) == "sent"
    assert events == ["text", "source", "smtp"]
    with admin_db.database() as db:
        row = db.execute("SELECT status,version,editorial_version,approved_recipient FROM drafts").fetchone()
        assert row["status"] == "approved"
        assert row["version"] == row["editorial_version"] == 2
        assert row["approved_recipient"] == "recipient@example.test"
        assert db.execute("SELECT action FROM reviews").fetchone()[0] == "auto_approved"
        assert db.execute("SELECT active FROM users WHERE id=0").fetchone()[0] == 0


def test_fresh_occasion_rejection_prevents_smtp(client, monkeypatch):
    with admin_db.database() as db:
        db.execute("UPDATE contacts SET email='recipient@example.test',permission='allowed' WHERE id=1")
        db.execute(
            "INSERT INTO outreach_send_authorizations(contact_id,basis,evidence_ref,recorded_at) "
            "VALUES (1,'consent','synthetic consent record',?)",
            (admin_db.now(),),
        )
        db.execute(
            "INSERT INTO opportunities(contact_id,title,status,quality_tier,created_at) "
            "VALUES (1,'Old source','open','good',?)",
            (admin_db.now(),),
        )
        db.execute(
            "INSERT INTO drafts(contact_id,opportunity_id,subject,body,editorial_status,"
            "editorial_version,created_at,updated_at) "
            "VALUES (1,1,'Campaign','Hello','ready',1,?,?)",
            (admin_db.now(), admin_db.now()),
        )
    monkeypatch.setattr(outreach_autopilot.draft_rewrite, "rewrite", lambda *a, **kw: "ready")
    monkeypatch.setattr(outreach_autopilot.quality, "assess", lambda *a: "watch")
    monkeypatch.setattr(
        outreach_autopilot.outreach_delivery,
        "send",
        lambda *a: (_ for _ in ()).throw(AssertionError("unexpected SMTP")),
    )
    assert outreach_autopilot.process(1) == "discarded"
    with admin_db.database() as db:
        assert db.execute("SELECT count(*) FROM drafts").fetchone()[0] == 0
        assert db.execute("SELECT status FROM opportunities").fetchone()[0] == "dismissed"


def test_missing_official_address_is_retried_on_later_day(client, monkeypatch):
    monkeypatch.setenv("OUTREACH_AUTOMATION_ENABLED", "1")
    with admin_db.database() as db:
        oid = db.execute(
            "INSERT INTO opportunities(contact_id,title,status,quality_tier,source_key,"
            "published_at,preparation_state,created_at) "
            "VALUES (1,'Relevant','open','good','source:retry',?,'needs_attention',?)",
            (str(outreach.today()), admin_db.now()),
        ).lastrowid
        did = db.execute(
            "INSERT INTO drafts(contact_id,opportunity_id,subject,body,editorial_status,"
            "editorial_version,created_at,updated_at) "
            "VALUES (1,?,'Campaign','Hello','ready',1,?,?)",
            (oid, admin_db.now(), admin_db.now()),
        ).lastrowid
        db.execute("UPDATE opportunities SET preparation_draft_id=? WHERE id=?", (did, oid))
        db.execute(
            "INSERT INTO automation_jobs(kind,contact_id,opportunity_id,dedup_key,status,"
            "created_at,finished_at) VALUES ('prepare',1,?,?,'done',?,?)",
            (
                oid,
                f"prepare:{oid}",
                admin_db.now(),
                str(outreach.today() - timedelta(days=1)),
            ),
        )
    outreach.schedule()
    outreach.schedule()
    with admin_db.database() as db:
        row = db.execute("SELECT status,attempts FROM automation_jobs WHERE dedup_key=?", (f"prepare:{oid}",)).fetchone()
        assert tuple(row) == ("queued", 0)


def test_draft_with_cc_is_never_approved_automatically(client, monkeypatch):
    with admin_db.database() as db:
        db.execute("UPDATE contacts SET email='recipient@example.test',permission='allowed' WHERE id=1")
        db.execute(
            "INSERT INTO outreach_send_authorizations(contact_id,basis,evidence_ref,recorded_at) "
            "VALUES (1,'consent','synthetic consent record',?)",
            (admin_db.now(),),
        )
        db.execute(
            "INSERT INTO drafts(contact_id,subject,body,cc,editorial_status,"
            "editorial_version,created_at,updated_at) "
            "VALUES (1,'Campaign','Hello','[\"colleague@example.test\"]','ready',1,?,?)",
            (admin_db.now(), admin_db.now()),
        )
    monkeypatch.setattr(outreach_autopilot.draft_rewrite, "rewrite", lambda *a, **kw: "ready")
    monkeypatch.setattr(
        outreach_autopilot.outreach_delivery,
        "send",
        lambda *a: (_ for _ in ()).throw(AssertionError("unexpected SMTP")),
    )
    assert outreach_autopilot.process(1) == "held"
    with admin_db.database() as db:
        assert db.execute("SELECT status FROM drafts").fetchone()[0] == "draft"
