from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pwdlib import PasswordHash

from server import admin_db as storage
from server import (
    analytics,
    outreach,
    writing_style,
    outreach_delivery,
    mail_threads,
    preparation,
    opportunity_quality as quality,
)
from starlette.concurrency import run_in_threadpool
from server.contact_history import inherit_addresses, valid_address

ADMIN_ORIGIN = os.getenv("ADMIN_ORIGIN", "https://admin.thegreatlogout.org").rstrip("/")
COOKIE = "__Host-tgl_admin"
password_hash = PasswordHash.recommended()
DUMMY_HASH = password_hash.hash(secrets.token_urlsafe(24))
BASE = Path(__file__).resolve().parent
STATUS = {"researched", "contacted", "no_response", "dialogue", "paused", "closed"}
PERMISSIONS = {"unknown", "existing", "allowed", "blocked"}
CATEGORIES = {"media", "ngo", "science", "sport", "creator", "other"}


@asynccontextmanager
async def lifespan(app):
    storage.ensure_schema()
    with storage.database() as db:
        inherit_addresses(db)
    yield


app = FastAPI(
    title="The Great Logout Admin",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan,
)
app.include_router(analytics.router)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")


def message_key(row):
    # Bind forms to the displayed record even when SQLite later reuses an ID.
    return storage.message_fingerprint(
        json.dumps(
            [
                row[k]
                for k in (
                    "id",
                    "message_id",
                    "occurred_at",
                    "direction",
                    "subject",
                    "body",
                )
            ]
        )
    )


templates.env.globals["message_key"] = message_key
templates.env.globals["assisted_workflow"] = True


def checked_message(db, message_id, data):
    row = db.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
    if not row or not hmac.compare_digest(
        field(data, "message_key", 64), message_key(row)
    ):
        raise HTTPException(
            409, "Nachricht wurde geändert oder entfernt. Bitte neu laden."
        )
    return row


def redirect(path):
    return RedirectResponse(path, status_code=303)


def render(request, name, **context):
    return templates.TemplateResponse(
        request,
        name,
        {
            "user": getattr(request.state, "user", None),
            "csrf": getattr(request.state, "csrf", ""),
            **context,
        },
    )


@app.exception_handler(outreach_delivery.DeliveryError)
async def delivery_error(request, exc):
    response = render(request, "delivery_error.html", message=str(exc))
    response.status_code = 409
    return response


@app.middleware("http")
async def security(request, call_next):
    host = request.headers.get("host", "").split(":")[0]
    if host not in {
        urlsplit(ADMIN_ORIGIN).hostname,
        "127.0.0.1",
        "localhost",
        "testserver",
    }:
        return Response(status_code=400)
    path = request.url.path
    request.state.user = None
    request.state.csrf = ""
    public = path in {"/login", "/health", "/api/analytics/events"} or path.startswith(
        "/static/"
    )
    token = request.cookies.get(COOKIE, "")
    if token and path != "/api/analytics/events":
        with storage.database() as db:
            row = db.execute(
                """SELECT users.id, users.email, sessions.csrf FROM sessions
                JOIN users ON users.id=sessions.user_id
                WHERE token_hash=? AND expires_at>? AND users.active=1""",
                (hashlib.sha256(token.encode()).hexdigest(), storage.now()),
            ).fetchone()
        if row:
            request.state.user = dict(row)
            request.state.csrf = row["csrf"]
    if not public and not request.state.user:
        return redirect("/login")
    if (
        request.method == "POST"
        and path != "/api/analytics/events"
        and request.headers.get("origin", "").rstrip("/") != ADMIN_ORIGIN
    ):
        return Response(
            "Ungültiger Ursprung.", status_code=403, media_type="text/plain"
        )
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    script_policy = (
        "'self'" if request.url.path in {"/opportunities", "/review"} else "'none'"
    )
    response.headers["Content-Security-Policy"] = (
        f"default-src 'self'; script-src {script_policy}; style-src 'self'; "
        "img-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    )
    return response


async def form(request):
    data = await request.form(max_fields=30, max_files=0)
    if not hmac.compare_digest(str(data.get("csrf", "")), request.state.csrf):
        raise HTTPException(403, "Ungültige Formularfreigabe. Bitte neu laden.")
    return data


def field(data, key, limit=500, required=False):
    value = str(data.get(key, "")).strip()
    if len(value) > limit or "\x00" in value or (required and not value):
        raise HTTPException(400, "Bitte Eingaben und Feldlängen prüfen.")
    return value


def choice(data, key, options):
    value = field(data, key)
    if value not in options:
        raise HTTPException(400, "Ungültige Auswahl.")
    return value


def integer(data, key):
    try:
        return int(data.get(key, 0) or 0)
    except (TypeError, ValueError):
        raise HTTPException(400, "Ungültige Auswahl.") from None


def date_field(data, key):
    value = field(data, key, 10)
    if value:
        try:
            datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError:
            raise HTTPException(400, "Ungültiges Datum.") from None
    return value


def contact(db, contact_id):
    row = db.execute("SELECT * FROM contacts WHERE id=?", (contact_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Kontakt nicht gefunden.")
    return row


@app.get("/health")
def health():
    with storage.database() as db:
        db.execute("SELECT 1").fetchone()
    return {"status": "ok"}


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return render(request, "login.html", error=None)


@app.post("/login")
async def login(request: Request):
    data = await request.form(max_fields=3, max_files=0)
    email = field(data, "email", 254).lower()
    password = field(data, "password", 1024)
    with storage.database() as db:
        user = db.execute(
            "SELECT * FROM users WHERE lower(email)=? AND active=1", (email,)
        ).fetchone()
        try:
            valid = password_hash.verify(
                password, user["password_hash"] if user else DUMMY_HASH
            )
        except (ValueError, TypeError):
            valid = False
        if not user or not valid:
            return render(request, "login.html", error="Anmeldung fehlgeschlagen.")
        token = secrets.token_urlsafe(32)
        old = request.cookies.get(COOKIE, "")
        db.execute(
            "DELETE FROM sessions WHERE token_hash=?",
            (hashlib.sha256(old.encode()).hexdigest(),),
        )
        db.execute(
            "INSERT INTO sessions VALUES (?,?,?,?)",
            (
                hashlib.sha256(token.encode()).hexdigest(),
                user["id"],
                secrets.token_urlsafe(32),
                (datetime.now(UTC) + timedelta(hours=12)).isoformat(),
            ),
        )
    response = redirect("/")
    response.set_cookie(
        COOKIE, token, secure=True, httponly=True, samesite="strict", max_age=43200
    )
    return response


@app.post("/logout")
async def logout(request: Request):
    await form(request)
    with storage.database() as db:
        db.execute(
            "DELETE FROM sessions WHERE token_hash=?",
            (hashlib.sha256(request.cookies.get(COOKIE, "").encode()).hexdigest(),),
        )
    response = redirect("/login")
    response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict")
    return response


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    with storage.database() as db:
        counts = {
            key: db.execute(query).fetchone()[0]
            for key, query in {
                "contacts": "SELECT count(*) FROM contacts",
                "reviews": "SELECT count(*) FROM drafts WHERE status IN ('draft','approved')",
                "answers": "SELECT count(*) FROM messages WHERE direction='inbound' AND matched=1 AND automated=0 AND reviewed_at IS NULL",
                "unmatched": "SELECT count(*) FROM messages WHERE matched=0",
            }.items()
        }
        due = db.execute(
            "SELECT * FROM contacts WHERE next_date!='' AND next_date<=? "
            "AND status NOT IN ('closed','paused') ORDER BY next_date",
            (storage.now()[:10],),
        ).fetchall()
        jobs = db.execute("SELECT * FROM job_runs ORDER BY name").fetchall()
    return render(request, "dashboard.html", counts=counts, due=due, jobs=jobs)


@app.get("/analytics", response_class=HTMLResponse)
def analytics_page(request: Request, days: int = 30):
    return render(request, "analytics.html", report=analytics.report(days))


@app.get("/contacts", response_class=HTMLResponse)
def contacts(request: Request, q: str = ""):
    with storage.database() as db:
        rows = db.execute(
            "SELECT * FROM contacts WHERE organization LIKE ? OR person LIKE ? "
            "ORDER BY priority, organization LIMIT 500",
            ("%" + q[:100] + "%",) * 2,
        ).fetchall()
    return render(request, "contacts.html", contacts=rows, q=q[:100])


@app.get("/contacts/{contact_id}", response_class=HTMLResponse)
def contact_page(request: Request, contact_id: int):
    with storage.database() as db:
        row = contact(db, contact_id)
        reply_choices = mail_threads.choices(db, contact_id)
        default_reply = mail_threads.latest(db, contact_id, row["email"])
        history = db.execute(
            "SELECT * FROM messages WHERE contact_id=? ORDER BY occurred_at DESC",
            (contact_id,),
        ).fetchall()
        drafts = db.execute(
            "SELECT * FROM drafts WHERE contact_id=? ORDER BY id DESC", (contact_id,)
        ).fetchall()
        delivery_rows = db.execute(
            "SELECT s.draft_id,s.status,s.note,s.archive_status,s.accepted_at FROM outreach_deliveries s JOIN drafts d ON d.id=s.draft_id WHERE d.contact_id=? ORDER BY s.updated_at DESC",
            (contact_id,),
        ).fetchall()
    return render(
        request,
        "contact.html",
        contact=row,
        history=history,
        drafts=drafts,
        delivery_rows=delivery_rows,
        reply_choices=reply_choices,
        default_reply=default_reply,
    )


@app.post("/contacts")
async def save_contact(request: Request):
    data = await form(request)
    contact_id = integer(data, "id")
    message_id = integer(data, "message_id")
    email = field(data, "email", 254).lower()
    if email and (
        email.count("@") != 1
        or any(c.isspace() for c in email)
        or "\r" in email
        or "\n" in email
    ):
        raise HTTPException(400, "Ungültige E-Mail-Adresse.")
    priority = integer(data, "priority")
    if priority not in {1, 2, 3}:
        raise HTTPException(400, "Ungültige Priorität.")
    values = (
        field(data, "organization", 200, True),
        field(data, "person", 150),
        email,
        choice(data, "category", CATEGORIES),
        choice(data, "status", STATUS),
        choice(data, "permission", PERMISSIONS),
        priority,
        field(data, "notes", 12000),
        field(data, "next_step", 1000),
        date_field(data, "next_date"),
        storage.now(),
    )
    try:
        with storage.database() as db:
            db.execute("BEGIN IMMEDIATE")
            if message_id:
                message = checked_message(db, message_id, data)
                if contact_id or message["matched"]:
                    raise HTTPException(
                        409, "Nachricht ist bereits zugeordnet. Bitte neu laden."
                    )
            if contact_id:
                outreach_delivery.assert_editable(db, contact_id=contact_id)
                previous = contact(db, contact_id)
                if previous["email"] != email or previous["permission"] != values[5]:
                    db.execute(
                        "UPDATE drafts SET status='draft',version=version+1,review_at=NULL "
                        "WHERE contact_id=? AND status='approved'",
                        (contact_id,),
                    )
                db.execute(
                    """UPDATE contacts SET organization=?,person=?,email=?,category=?,status=?,
                    permission=?,priority=?,notes=?,next_step=?,next_date=?,updated_at=? WHERE id=?""",
                    (*values, contact_id),
                )
            else:
                contact_id = db.execute(
                    """INSERT INTO contacts
                    (organization,person,email,category,status,permission,priority,notes,next_step,next_date,
                    updated_at,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (*values, storage.now()),
                ).lastrowid
            if message_id:
                db.execute(
                    "UPDATE messages SET contact_id=?,matched=1 WHERE id=?",
                    (contact_id, message_id),
                )
    except sqlite3.IntegrityError:
        raise HTTPException(
            409, "Diese Adresse ist bereits einem Kontakt zugeordnet."
        ) from None
    with storage.database() as db:
        inherit_addresses(db)
    return redirect("/review" if message_id else f"/contacts/{contact_id}")


@app.post("/drafts")
async def save_draft(request: Request):
    data = await form(request)
    cid, did = integer(data, "contact_id"), integer(data, "id")
    subject = field(data, "subject", 200, True)
    if "\r" in subject or "\n" in subject:
        raise HTTPException(400, "Betreff muss einzeilig sein.")
    values = (
        subject,
        field(data, "body", 20000, True),
        field(data, "framing", 100),
        field(data, "campaign", 100),
        integer(data, "reply_message_id") or None,
        storage.now(),
    )
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        outreach_delivery.assert_editable(db, did)
        contact(db, cid)
        try:
            previous = mail_threads.selected(db, cid, values[-2])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if previous:
            values = (mail_threads.subject(previous), *values[1:])
        if did:
            db.execute(
                """INSERT OR IGNORE INTO draft_revisions
                (draft_id,version,subject,body,rationale,created_at)
                SELECT id,version,subject,body,rationale,? FROM drafts
                WHERE id=? AND contact_id=? AND version=? AND status!='sent'""",
                (storage.now(), did, cid, integer(data, "version")),
            )
            changed = db.execute(
                """UPDATE drafts SET subject=?,body=?,framing=?,campaign=?,reply_message_id=?,updated_at=?,
                status='draft',version=version+1,review_at=NULL,approved_recipient='',
                editorial_status='',editorial_report='{}',editorial_version=0 WHERE id=? AND contact_id=?
                AND version=? AND status!='sent' """,
                (*values, did, cid, integer(data, "version")),
            )
            if changed.rowcount != 1:
                raise HTTPException(
                    409,
                    "Entwurf wurde bereits geändert oder versendet. Bitte neu laden.",
                )
        else:
            db.execute(
                """INSERT INTO drafts (subject,body,framing,campaign,reply_message_id,updated_at,contact_id,created_at)
                VALUES (?,?,?,?,?,?,?,?)""",
                (*values, cid, storage.now()),
            )
    return redirect("/review")


@app.get("/review", response_class=HTMLResponse)
def review(request: Request):
    with storage.database() as db:
        outreach_delivery.recover_stalled(db)
        deliveries = {
            r["draft_id"]: dict(r)
            for r in db.execute(
                "SELECT draft_id,status,note,archive_status FROM outreach_deliveries"
            )
        }
        drafts = db.execute("""SELECT drafts.*,contacts.organization,contacts.permission,contacts.notes,
            contacts.next_step,contacts.email,contacts.email_source FROM drafts JOIN contacts ON contacts.id=drafts.contact_id
            WHERE drafts.status!='sent' ORDER BY CASE drafts.status WHEN 'draft' THEN 0
            WHEN 'approved' THEN 1 ELSE 2 END, drafts.updated_at DESC""").fetchall()
        assessments = {
            o["id"]: quality.summary(o)
            for o in db.execute("SELECT * FROM opportunities")
        }
        drafts = [
            dict(
                d,
                cc=outreach_delivery.stored_cc(d["cc"]),
                editorial=preparation.editorial_summary(d),
                quality=assessments.get(
                    d["opportunity_id"],
                    {
                        "tier": "manual",
                        "score": 0,
                        "reason": "",
                        "startpoint": "",
                        "allowed": True,
                    },
                ),
            )
            for d in drafts
        ]
        drafts.sort(
            key=lambda d: (
                not d["quality"]["allowed"],
                -(d["quality"]["score"] if d["opportunity_id"] else 0),
                -d["id"],
            )
        )
        reply_choices = {
            cid: mail_threads.choices(db, cid)
            for cid in {d["contact_id"] for d in drafts}
        }
        reply_messages = {m["id"]: m for rows in reply_choices.values() for m in rows}
        unmatched = db.execute(
            "SELECT * FROM messages WHERE matched=0 ORDER BY occurred_at DESC"
        ).fetchall()
        unmatched = [dict(row) for row in unmatched]
        for row in unmatched:
            peers = json.loads(row["peer_addresses"])
            row["suggested_email"] = peers[0] if len(peers) == 1 else ""
        issues = db.execute(
            "SELECT contact_address_issues.*,contacts.organization FROM contact_address_issues JOIN contacts ON contacts.id=contact_id"
        ).fetchall()
        contacts_list = db.execute(
            "SELECT id,organization FROM contacts ORDER BY organization"
        ).fetchall()
        replies = db.execute("""SELECT messages.*,contacts.organization FROM messages
            JOIN contacts ON contacts.id=messages.contact_id WHERE direction='inbound'
            AND matched=1 AND automated=0 AND reviewed_at IS NULL ORDER BY occurred_at DESC""").fetchall()
        outcome = None
        for kind in ("sent", "rejected", "deferred"):
            value = request.query_params.get(kind, "")
            if value.isdigit():
                done = db.execute(
                    "SELECT drafts.id,drafts.contact_id,drafts.deferred_until,contacts.organization FROM drafts JOIN contacts ON contacts.id=drafts.contact_id WHERE drafts.id=? AND drafts.status=?",
                    (int(value), kind),
                ).fetchone()
                if done:
                    outcome = dict(done, kind=kind)
    return render(
        request,
        "review.html",
        outcome=outcome,
        drafts=drafts,
        unmatched=unmatched,
        contacts=contacts_list,
        replies=replies,
        address_issues=issues,
        reply_choices=reply_choices,
        reply_messages=reply_messages,
        deliveries=deliveries,
        direct_send_available=outreach_delivery.available(),
        direct_sender=outreach_delivery.configuration()["sender"],
        direct_reply_to=outreach_delivery.configuration()["reply_to"],
    )


@app.post("/drafts/{draft_id}/review")
async def decide(request: Request, draft_id: int):
    data = await form(request)
    action = choice(data, "action", {"approved", "deferred", "rejected"})
    note = field(data, "note", 1000)
    defer_until = date_field(data, "deferred_until")
    if action == "deferred" and not defer_until:
        defer_until = (datetime.now(UTC) + timedelta(days=7)).date().isoformat()
    if action == "deferred" and defer_until <= storage.now()[:10]:
        raise HTTPException(400, "Bitte ein zukünftiges Wiedervorlagedatum wählen.")
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        outreach_delivery.assert_editable(db, draft_id)
        row = db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
        if (
            not row
            or row["version"] != integer(data, "version")
            or row["status"] == "sent"
        ):
            raise HTTPException(409, "Entwurf wurde geändert. Bitte neu laden.")
        recipient = contact(db, row["contact_id"])
        approved_email = ""
        if action == "approved":
            try:
                quality.require_draft(db, row)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            outreach_delivery.assert_editable(db, contact_id=recipient["id"])
            approved_email = field(data, "recipient", 254).lower() or recipient["email"]
            if (
                not valid_address(approved_email)
                or recipient["permission"] == "blocked"
            ):
                raise HTTPException(400, "Empfänger fehlt oder Kontakt ist gesperrt.")
            if (
                recipient["permission"] not in {"allowed", "existing"}
                and field(data, "contact_review") != "confirmed"
            ):
                raise HTTPException(
                    400, "Kontakt bitte direkt in diesem Review prüfen."
                )
            if not outreach.eligible(db, recipient["id"]):
                raise HTTPException(
                    400, "Kontakt pausiert oder Kontaktwiderspruch noch ungeprüft."
                )
            conflict = db.execute(
                "SELECT id FROM contacts WHERE lower(email)=? AND id!=? UNION SELECT contact_id FROM contact_addresses WHERE address=? AND contact_id!=?",
                (approved_email, recipient["id"], approved_email, recipient["id"]),
            ).fetchone()
            if conflict:
                raise HTTPException(409, "Adresse gehört zu einem anderen Kontakt.")
            # CC is reviewed together with recipient and text, never added later.
            cc = outreach_delivery.parse_cc(field(data, "cc", 1500))
            problem = outreach_delivery.cc_problem(db, recipient["id"], approved_email, cc)
            if problem:
                raise HTTPException(400, problem)
            db.execute("UPDATE drafts SET cc=? WHERE id=?", (json.dumps(cc), draft_id))
            if approved_email != recipient["email"]:
                db.execute(
                    "UPDATE drafts SET status='draft',version=version+1,review_at=NULL WHERE contact_id=? AND status='approved' AND id!=?",
                    (recipient["id"], draft_id),
                )
            db.execute(
                "UPDATE contacts SET email=?,permission=CASE WHEN permission='unknown' THEN 'allowed' ELSE permission END,updated_at=? WHERE id=?",
                (approved_email, storage.now(), recipient["id"]),
            )
        db.execute(
            "UPDATE drafts SET approved_recipient=?,deferred_until=? WHERE id=?",
            (approved_email, defer_until if action == "deferred" else "", draft_id),
        )
        db.execute(
            """UPDATE drafts SET status=?,review_note=?,review_at=?,updated_at=?,
            editorial_version=CASE WHEN editorial_version=version THEN version+1 ELSE editorial_version END,
            version=version+1 WHERE id=?""",
            (action, note, storage.now(), storage.now(), draft_id),
        )
        db.execute(
            "INSERT INTO reviews (draft_id,user_id,action,note,created_at) VALUES (?,?,?,?,?)",
            (draft_id, request.state.user["id"], action, note, storage.now()),
        )
    if action in {"rejected", "deferred"}:
        # Continue with the next open draft instead of the archived card.
        return redirect(f"/review?{action}={draft_id}#drafts")
    return redirect(f"/review#draft-{draft_id}")


@app.post("/drafts/{draft_id}/send")
async def send_draft(request: Request, draft_id: int):
    data = await form(request)
    if field(data, "confirm") != "send":
        raise outreach_delivery.DeliveryError(
            "Bitte den ausdrücklichen Versandknopf verwenden."
        )
    await run_in_threadpool(
        outreach_delivery.send,
        draft_id,
        integer(data, "version"),
        request.state.user["id"],
    )
    with storage.database() as db:
        draft = db.execute(
            "SELECT contact_id,status FROM drafts WHERE id=?", (draft_id,)
        ).fetchone()
    if draft and draft["status"] == "sent":
        return redirect(f"/review?sent={draft_id}#drafts")
    return redirect(f"/review#draft-{draft_id}")


@app.post("/drafts/{draft_id}/delivery-resolve")
async def resolve_delivery(request: Request, draft_id: int):
    data = await form(request)
    if field(data, "confirm") != "checked":
        raise outreach_delivery.DeliveryError(
            "Bitte das Ergebnis der Versandprüfung ausdrücklich bestätigen."
        )
    await run_in_threadpool(
        outreach_delivery.resolve,
        draft_id,
        request.state.user["id"],
        choice(data, "decision", {"sent", "not_sent"}),
        field(data, "note", 1000, True),
        date_field(data, "occurred_at"),
    )
    return redirect("/review")


@app.post("/drafts/{draft_id}/archive")
async def archive_delivery(request: Request, draft_id: int):
    await form(request)
    with outreach_delivery.delivery_lock(draft_id):
        with storage.database() as db:
            row = db.execute(
                "SELECT * FROM outreach_deliveries WHERE draft_id=? AND status='sent'",
                (draft_id,),
            ).fetchone()
            if not row:
                raise outreach_delivery.DeliveryError(
                    "Kein bestätigter Direktversand vorhanden."
                )
            cid = db.execute(
                "SELECT contact_id FROM drafts WHERE id=?", (draft_id,)
            ).fetchone()[0]
        await run_in_threadpool(outreach_delivery.archive, dict(row))
    return redirect(f"/contacts/{cid}?delivery={draft_id}")


@app.post("/drafts/{draft_id}/export")
async def export_draft(request: Request, draft_id: int):
    data = await form(request)
    with storage.database() as db:
        outreach_delivery.assert_editable(db, draft_id)
        row = db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()
        if (
            not row
            or row["status"] != "approved"
            or row["version"] != integer(data, "version")
        ):
            raise HTTPException(409, "Aktuelle Freigabe erforderlich.")
        try:
            quality.require_draft(db, row)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        recipient = contact(db, row["contact_id"])
        if (
            recipient["permission"] not in {"allowed", "existing"}
            or not recipient["email"]
            or (
                row["approved_recipient"]
                and row["approved_recipient"] != recipient["email"]
            )
            or not outreach.eligible(db, recipient["id"])
        ):
            raise HTTPException(400, "Versandberechtigung fehlt.")
        cc = outreach_delivery.stored_cc(row["cc"])
        problem = outreach_delivery.cc_problem(db, recipient["id"], recipient["email"], cc)
        if problem:
            raise HTTPException(409, problem + " Erneute Prüfung erforderlich.")
    message = EmailMessage()
    message["To"] = recipient["email"]
    if cc:
        message["Cc"] = ", ".join(cc)
    message["Subject"] = row["subject"]
    message["X-Unsent"] = "1"
    message["Message-ID"] = (
        f"<tgl-draft-{draft_id}-v{row['version']}@thegreatlogout.org>"
    )
    sender, reply_to = (
        os.getenv("OUTREACH_FROM", ""),
        os.getenv("OUTREACH_REPLY_TO", ""),
    )
    if valid_address(sender):
        message["From"] = sender
    if valid_address(reply_to):
        message["Reply-To"] = reply_to
    with storage.database() as db:
        try:
            mail_threads.apply_headers(db, message, row)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    message.set_content(row["body"])
    return Response(
        message.as_bytes(),
        media_type="message/rfc822",
        headers={"Content-Disposition": f'attachment; filename="draft-{draft_id}.eml"'},
    )


@app.post("/messages")
async def log_message(request: Request):
    data = await form(request)
    cid = integer(data, "contact_id")
    direction = choice(data, "direction", {"inbound", "outbound"})
    did = integer(data, "draft_id") or None
    logged_mid = None
    thread_headers = {}
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        contact(db, cid)
        if did:
            outreach_delivery.assert_editable(db, did)
            row = db.execute(
                "SELECT * FROM drafts WHERE id=? AND contact_id=?", (did, cid)
            ).fetchone()
            if (
                not row
                or row["status"] != "approved"
                or row["version"] != integer(data, "version")
            ):
                raise HTTPException(
                    409,
                    "Aktuelle Freigabe erforderlich; bereits protokollierte Sendungen werden nicht wiederholt.",
                )
            try:
                thread_headers = mail_threads.headers(db, row)
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
            subject, body = row["subject"], row["body"]
            logged_mid = f"<tgl-draft-{did}-v{row['version']}@thegreatlogout.org>"
            direction = "outbound"
            db.execute(
                "UPDATE drafts SET status='sent',version=version+1,updated_at=? WHERE id=?",
                (storage.now(), did),
            )
        else:
            subject, body = (
                field(data, "subject", 200, True),
                field(data, "body", 20000, True),
            )
        occurred = date_field(data, "occurred_at")
        if not occurred:
            raise HTTPException(400, "Datum erforderlich.")
        db.execute(
            """INSERT INTO messages (contact_id,draft_id,direction,subject,body,occurred_at,message_id,in_reply_to,references_json)
            VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                cid,
                did,
                direction,
                subject,
                body,
                occurred,
                logged_mid,
                thread_headers.get("In-Reply-To", ""),
                json.dumps(thread_headers.get("References", "").split()),
            ),
        )
        db.execute(
            "UPDATE contacts SET status=?,updated_at=? WHERE id=?",
            ("dialogue" if direction == "inbound" else "contacted", storage.now(), cid),
        )
    return redirect(f"/contacts/{cid}")


@app.post("/messages/{message_id}/match")
async def match_message(request: Request, message_id: int):
    data = await form(request)
    cid = integer(data, "contact_id")
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = checked_message(db, message_id, data)
        if row["matched"]:
            raise HTTPException(
                409, "Nachricht ist bereits zugeordnet. Bitte neu laden."
            )
        contact(db, cid)
        db.execute(
            "UPDATE messages SET contact_id=?,matched=1 WHERE id=? AND matched=0",
            (cid, message_id),
        )
        inherit_addresses(db)
    return redirect("/review")


@app.post("/messages/{message_id}/remove")
async def remove_message(request: Request, message_id: int):
    data = await form(request)
    if field(data, "confirm") != "remove":
        raise HTTPException(400, "Bitte das Entfernen bestätigen.")
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = checked_message(db, message_id, data)
        if row["message_id"]:
            db.execute(
                "INSERT OR IGNORE INTO excluded_messages VALUES (?,?)",
                (storage.message_fingerprint(row["message_id"]), storage.now()),
            )
        for dependent in db.execute(
            "SELECT id FROM drafts WHERE reply_message_id=?", (message_id,)
        ):
            outreach_delivery.assert_editable(db, dependent["id"])
        # A removed reply reference must never retain a send approval.
        db.execute(
            """UPDATE drafts SET reply_message_id=NULL, version=version+1,
            status=CASE WHEN status='sent' THEN status ELSE 'draft' END,
            review_at=NULL,updated_at=? WHERE reply_message_id=?""",
            (storage.now(), message_id),
        )
        db.execute("DELETE FROM messages WHERE id=?", (message_id,))
    return redirect("/review")


@app.post("/messages/{message_id}/reviewed")
async def reviewed_message(request: Request, message_id: int):
    data = await form(request)
    with storage.database() as db:
        db.execute("BEGIN IMMEDIATE")
        checked_message(db, message_id, data)
        db.execute(
            "UPDATE messages SET reviewed_at=? WHERE id=? AND direction='inbound'",
            (storage.now(), message_id),
        )
    return redirect("/review")


@app.get("/opportunities", response_class=HTMLResponse)
def opportunities(request: Request, view: str = "recommended"):
    from server.preparation import refresh

    with storage.database() as db:
        refresh(db)
        rows = db.execute(
            "SELECT opportunities.*, contacts.organization FROM opportunities LEFT JOIN contacts "
            "ON contacts.id=opportunities.contact_id ORDER BY opportunities.score DESC,opportunities.id DESC"
        ).fetchall()
        rows = [dict(o, quality=quality.summary(o)) for o in rows]
        held_count = sum(
            o["status"] == "open" and not o["quality"]["allowed"] for o in rows
        )
        rows = [o for o in rows if (not o["quality"]["allowed"]) == (view == "held")]
        recipients = db.execute(
            "SELECT id,organization FROM contacts ORDER BY organization"
        ).fetchall()
    return render(
        request,
        "opportunities.html",
        opportunities=rows,
        contacts=recipients,
        held_count=held_count,
        quality_view=view,
    )


@app.post("/opportunities")
async def new_opportunity(request: Request):
    data = await form(request)
    url = field(data, "source_url", 1000)
    if url and urlsplit(url).scheme not in {"https", "http"}:
        raise HTTPException(400, "Bitte eine HTTP(S)-Quelle angeben.")
    cid = integer(data, "contact_id") or None
    with storage.database() as db:
        if cid:
            contact(db, cid)
        inserted = db.execute(
            "INSERT INTO opportunities (contact_id,title,source_url,reason,cta,created_at) VALUES (?,?,?,?,?,?)",
            (
                cid,
                field(data, "title", 200, True),
                url,
                field(data, "reason", 3000),
                field(data, "cta", 1000),
                storage.now(),
            ),
        )
        if cid:
            from server import preparation

            try:
                preparation.enqueue(db, cid, inserted.lastrowid)
            except ValueError:
                preparation.state(
                    db,
                    inserted.lastrowid,
                    "needs_attention",
                    "Kontakt pausiert, gesperrt oder Widerspruch ungeprüft.",
                )
    outreach.wake_worker()
    return redirect("/opportunities?notice=queued" if cid else "/opportunities")


@app.get("/guide", response_class=HTMLResponse)
def guide(request: Request):
    # Read the campaign's own guide database; no NDS process or settings import.
    path = Path(os.getenv("DATABASE_PATH", storage.ROOT / "data" / "thegreatlogout.db"))
    counts = {}
    if path.exists():
        db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        try:
            counts = dict(
                db.execute("SELECT status,count(*) FROM subscribers GROUP BY status")
            )
            counts["sent"] = db.execute(
                "SELECT count(*) FROM email_sends WHERE sent_at IS NOT NULL"
            ).fetchone()[0]
            counts["pending"] = (
                db.execute("""SELECT count(*) FROM email_sends JOIN subscribers ON subscribers.id=subscriber_id
                WHERE sent_at IS NULL AND subscribers.status='active' """).fetchone()[0]
            )
            counts["errors"] = db.execute(
                "SELECT count(*) FROM email_sends WHERE sent_at IS NULL AND error IS NOT NULL"
            ).fetchone()[0]
        finally:
            db.close()
    return render(request, "guide.html", counts=counts)


@app.get("/settings", response_class=HTMLResponse)
def settings(request: Request):
    with storage.database() as db:
        note, version = writing_style.read(db)
    return render(
        request,
        "settings.html",
        writing_note=note,
        writing_version=version,
        imap=bool(
            os.getenv("OUTREACH_IMAP_USER") and os.getenv("OUTREACH_IMAP_PASSWORD")
        ),
    )


@app.post("/settings/writing")
async def change_writing_note(request: Request):
    data = await form(request)
    note = field(data, "writing_note", 6000, True)
    with storage.database() as db:
        try:
            writing_style.save(db, note, integer(data, "version"))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
    return redirect("/settings?writing_saved=1")


@app.post("/settings/password")
async def change_password(request: Request):
    data = await form(request)
    new = field(data, "new_password", 1024, True)
    if len(new) < 14:
        raise HTTPException(400, "Bitte mindestens 14 Zeichen verwenden.")
    with storage.database() as db:
        user = db.execute(
            "SELECT * FROM users WHERE id=?", (request.state.user["id"],)
        ).fetchone()
        if not password_hash.verify(
            field(data, "old_password", 1024), user["password_hash"]
        ):
            raise HTTPException(400, "Aktuelles Passwort stimmt nicht.")
        db.execute(
            "UPDATE users SET password_hash=? WHERE id=?",
            (password_hash.hash(new), user["id"]),
        )
        db.execute("DELETE FROM sessions WHERE user_id=?", (user["id"],))
    return redirect("/login")


@app.get("/outreach", response_class=HTMLResponse)
def outreach_page(request: Request):
    with storage.database() as db:
        result = outreach.report(db)
    return render(
        request,
        "outreach.html",
        report=result,
        ai_ready=outreach.ai_client.configured(),
        automation_active=os.getenv("OUTREACH_AUTOMATION_ENABLED") == "1",
    )


@app.post("/outreach/jobs")
async def queue_outreach(request: Request):
    data = await form(request)
    kind = choice(data, "kind", {"radar", "draft"})
    cid = integer(data, "contact_id") or None
    oid = integer(data, "opportunity_id") or None
    notice = "queued"
    target = "/opportunities" if oid else "/outreach"
    with storage.database() as db:
        try:
            if oid and kind == "draft":
                from server import preparation

                o = db.execute(
                    "SELECT * FROM opportunities WHERE id=? AND contact_id=?",
                    (oid, cid),
                ).fetchone()
                if not o:
                    raise ValueError("Anlass passt nicht zum Kontakt")
                if o["preparation_draft_id"] and o["preparation_state"] in {
                    "ready",
                    "reviewed",
                }:
                    return redirect(f"/review#draft-{o['preparation_draft_id']}")
                added = preparation.enqueue(db, cid, oid, retry=True)
            else:
                added = outreach.enqueue(db, kind, cid, oid)
            if not added:
                notice = "existing"
        except ValueError:
            notice = "unavailable"
    outreach.wake_worker()
    return redirect(
        f"{target}?notice={notice}" + (f"#opportunity-{oid}" if oid else "")
    )


@app.post("/outreach/jobs/{job_id}/retry")
async def retry_outreach(request: Request, job_id: int):
    await form(request)
    with storage.database() as db:
        db.execute(
            "UPDATE automation_jobs SET status='queued',result='' WHERE id=? AND status='failed' AND attempts<3",
            (job_id,),
        )
    outreach.wake_worker()
    return redirect("/outreach?notice=queued")


@app.post("/opportunities/{opportunity_id}/dismiss")
async def dismiss_opportunity(request: Request, opportunity_id: int):
    await form(request)
    with storage.database() as db:
        db.execute(
            "UPDATE opportunities SET status='dismissed' WHERE id=?", (opportunity_id,)
        )
    return redirect("/opportunities")


@app.post("/settings/backup-key")
async def download_backup_key(request: Request):
    await form(request)
    from server.offsite_backup import key_path

    path = key_path()
    if not path.is_file():
        raise HTTPException(404, "Wiederherstellungsschlüssel noch nicht erstellt.")
    return Response(
        path.read_bytes(),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": 'attachment; filename="thegreatlogout-recovery.key"'
        },
    )
