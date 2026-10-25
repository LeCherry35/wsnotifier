"""The ops service: the one HTTP door that changes the database.

Pinned: nothing answers without the token; the pending list and its one-number
cursor; Verify, Decline and Undo through `set_review`'s rules; and a bad
request changing nothing.
"""

from __future__ import annotations

import hashlib

import pytest
from sqlalchemy.orm import sessionmaker
from starlette.testclient import TestClient

from wsnotifier import ops
from wsnotifier.config import ConfigError
from wsnotifier.models import EventStream
from tests.test_live_due import _event
from tests.test_stream_review import OTHER, URL, _stream

TOKEN = "ops-token-with-enough-randomness"
DIGEST = hashlib.sha256(TOKEN.encode()).hexdigest()
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def client(session):
    # The test's rolled-back connection: a commit inside a request is a
    # savepoint released, and the test's rollback still undoes it.
    factory = sessionmaker(
        bind=session.connection(),
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    with TestClient(ops.build_app(factory, DIGEST)) as value:
        yield value


def test_health_needs_no_token(client):
    assert client.get("/healthz").status_code == 200


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}])
def test_nothing_else_answers_without_the_token(client, headers):
    assert client.get("/streams/pending", headers=headers).status_code == 401
    assert client.post("/streams/1/review", json={"state": "declined"}, headers=headers).status_code == 401


def test_the_pending_list_is_newest_first_with_a_one_number_cursor(client, session):
    event = _event(session)
    old = _stream(session, event, url=OTHER)
    new = _stream(session, event)
    first = client.get("/streams/pending", headers=AUTH).json()
    assert first["pending"] == 2
    assert first["stream"]["id"] == new.id
    assert first["stream"]["event"]["name"] == event.name
    nxt = client.get(f"/streams/pending?before={new.id}", headers=AUTH).json()
    assert nxt["stream"]["id"] == old.id
    assert client.get("/streams/pending?before=x", headers=AUTH).status_code == 400


def test_decline_then_a_second_press_then_undo(client, session):
    event = _event(session)
    old = _stream(session, event, url=OTHER)
    row = _stream(session, event)

    declined = client.post(f"/streams/{row.id}/review", json={"state": "declined"}, headers=AUTH).json()
    assert declined["changed"] and declined["stream"]["review_state"] == "declined"
    assert declined["next"]["id"] == old.id and declined["pending"] == 1

    again = client.post(f"/streams/{row.id}/review", json={"state": "verified"}, headers=AUTH).json()
    assert not again["changed"] and again["stream"]["review_state"] == "declined"

    undone = client.post(f"/streams/{row.id}/review", json={"state": "pending"}, headers=AUTH).json()
    assert undone["changed"] and undone["stream"]["review_state"] == "pending"
    session.expire_all()
    assert session.get(EventStream, row.id).review_state == "pending"


def test_the_card_gets_every_link_reviewed_since_it_was_sent(client, session):
    import time

    event = _event(session)
    old = _stream(session, event, url=OTHER)
    row = _stream(session, event)
    since = int(time.time())
    body = lambda state: {"state": state, "since": since}  # noqa: E731

    client.post(f"/streams/{row.id}/review", json=body("declined"), headers=AUTH)
    after = client.post(f"/streams/{old.id}/review", json=body("verified"), headers=AUTH).json()
    assert [(r["id"], r["review_state"]) for r in after["reviewed"]] == [
        (row.id, "declined"),
        (old.id, "verified"),
    ]
    undone = client.post(f"/streams/{row.id}/review", json=body("pending"), headers=AUTH).json()
    assert [r["id"] for r in undone["reviewed"]] == [old.id], "an undone link leaves the run"
    page = client.get(f"/streams/pending?since={since}", headers=AUTH).json()
    assert [r["id"] for r in page["reviewed"]] == [old.id]
    assert client.get("/streams/pending", headers=AUTH).json()["reviewed"] == []
    assert client.get("/streams/pending?since=soon", headers=AUTH).status_code == 400


@pytest.mark.parametrize(
    ("path", "body", "status"),
    [
        ("/streams/1/review", {"state": "maybe"}, 400),
        ("/streams/1/review", ["declined"], 400),
        ("/streams/x/review", {"state": "declined"}, 400),
        ("/streams/999999999/review", {"state": "declined"}, 404),
    ],
)
def test_a_bad_request_changes_nothing(client, path, body, status):
    assert client.post(path, json=body, headers=AUTH).status_code == status


def test_the_service_will_not_start_without_its_own_role(monkeypatch):
    monkeypatch.delenv(ops.DATABASE_VARIABLE, raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://wsn:wsn@db/wsnotifier")
    with pytest.raises(ConfigError):
        ops.resolve_database_url()
    assert ops.main(["--port", "0"]) == 2


# --- the role: what Postgres lets wsn_ops do --------------------------------------
ROLE_SQL = __import__("pathlib").Path(__file__).resolve().parents[1] / "docker" / "ops-role.sql"


def _role_statements() -> list[str]:
    """docker/ops-role.sql as plain SQL: psql's meta-commands out, a test password in."""
    lines = [
        line
        for line in ROLE_SQL.read_text(encoding="utf-8").splitlines()
        if not line.startswith("\\") and not line.lstrip().startswith("--")
    ]
    sql = "\n".join(lines).replace(":'pw'", "'test-only'")
    parts, current, in_do = [], [], False
    for line in sql.splitlines():
        current.append(line)
        if line.strip().startswith("DO $$"):
            in_do = True
        if in_do and line.strip() == "$$;":
            in_do = False
        if not in_do and line.rstrip().endswith(";"):
            parts.append("\n".join(current))
            current = []
    return [p for p in parts if p.strip()]


def test_wsn_ops_can_set_the_review_and_nothing_else(session):
    """Run inside the test's transaction - CREATE ROLE and GRANT roll back too."""
    import psycopg
    from sqlalchemy import text
    from sqlalchemy.exc import ProgrammingError

    from wsnotifier import stream_review

    event = _event(session)
    row = _stream(session, event)
    for statement in _role_statements():
        session.execute(text(statement))
    session.execute(text("SET LOCAL ROLE wsn_ops"))

    assert stream_review.pending_page(session)["stream"]["id"] == row.id
    assert stream_review.set_review(session, row.id, "declined")

    for forbidden in (
        f"UPDATE event_streams SET title = 'x' WHERE id = {row.id}",
        f"DELETE FROM event_streams WHERE id = {row.id}",
        "DELETE FROM events",
        "UPDATE stream_watches SET state = 'pending'",
        "SELECT count(*) FROM telegram_posts",
    ):
        nested = session.begin_nested()
        with pytest.raises(ProgrammingError) as refused:
            session.execute(text(forbidden))
        # By type: the message is in the server's language.
        assert isinstance(refused.value.orig, psycopg.errors.InsufficientPrivilege), forbidden
        nested.rollback()
