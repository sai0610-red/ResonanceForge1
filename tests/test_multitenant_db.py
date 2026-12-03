"""Multi-tenant database layer: Alembic migrations, org CRUD, strict tenant isolation.

Runs on SQLite by default; set RF_TEST_DATABASE_URL to run the same tests on PostgreSQL
(CI does this in a separate job with a postgres:16 service).
"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect

import app.api as api
from app.core.config import get_settings
from app.rag import service as rag
from app.tenancy import TenantContext, get_tenant
from tests.conftest import PG_URL

SOP = "Returns SOP\n\nRMA requests arrive by email and are keyed into the ERP by the desk."


def _two_orgs(db):
    with db.session_scope() as s:
        a = db.create_organization(s, name="Acme Fabrication")
        b = db.create_organization(s, name="Bravo Foods")
        return a.id, b.id


def _assessment(db, org_id, **kw):
    return db.create_assessment(org_id=org_id, question="Triage work orders", status="completed", **kw)


# --- migrations ---------------------------------------------------------------


def test_migration_creates_multitenant_schema(saas_db):
    insp = inspect(saas_db.get_engine())
    tables = set(insp.get_table_names())
    assert {
        "organizations", "users", "memberships", "invitations", "api_keys", "usage_events",
        "assessments", "document_sets", "documents", "alembic_version",
    } <= tables
    cols = {c["name"] for c in insp.get_columns("assessments")}
    assert {"org_id", "is_public", "created_by"} <= cols
    assert "org_id" in {c["name"] for c in insp.get_columns("documents")}
    assert "org_id" in {c["name"] for c in insp.get_columns("document_sets")}
    org_cols = {c["name"] for c in insp.get_columns("organizations")}
    assert {
        "plan_tier", "stripe_customer_id", "stripe_subscription_id", "subscription_status",
        "monthly_assessment_limit", "seat_limit",
    } <= org_cols
    uniques = {tuple(u["column_names"]) for u in insp.get_unique_constraints("memberships")}
    assert ("org_id", "user_id") in uniques


def test_migration_downgrade_and_reupgrade(saas_db):
    from alembic import command

    cfg = saas_db._alembic_config()
    with saas_db.get_engine().begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "base")
    assert "organizations" not in inspect(saas_db.get_engine()).get_table_names()
    saas_db.ensure_db()
    assert "organizations" in inspect(saas_db.get_engine()).get_table_names()


def test_ensure_db_is_idempotent(saas_db):
    saas_db.ensure_db()
    saas_db.ensure_db()
    org = saas_db.get_or_create_demo_org()
    assert saas_db.get_or_create_demo_org()["id"] == org["id"]


@pytest.mark.skipif(bool(PG_URL), reason="legacy upgrade only applies to pre-SaaS SQLite files")
def test_legacy_sqlite_file_is_upgraded_in_place(tmp_path, monkeypatch):
    from app import db

    data = tmp_path / "data"
    data.mkdir()
    conn = sqlite3.connect(str(data / "resonanceforge.db"))
    conn.executescript(
        """
        CREATE TABLE assessments (id TEXT PRIMARY KEY, created_at TEXT NOT NULL,
            status TEXT NOT NULL, company_name TEXT, industry TEXT, company_size TEXT,
            role_title TEXT, primary_systems TEXT, constraints TEXT, success_metric TEXT,
            question TEXT NOT NULL, report_json TEXT, error TEXT, share_token TEXT UNIQUE,
            checklist_json TEXT, document_set_id TEXT);
        CREATE TABLE document_sets (id TEXT PRIMARY KEY, created_at TEXT NOT NULL);
        CREATE TABLE documents (id TEXT PRIMARY KEY, set_id TEXT NOT NULL REFERENCES
            document_sets(id) ON DELETE CASCADE, label TEXT NOT NULL, filename TEXT NOT NULL,
            created_at TEXT NOT NULL, char_count INTEGER NOT NULL, chunks_json TEXT NOT NULL);
        INSERT INTO assessments (id, created_at, status, question, share_token)
            VALUES ('legacy-1', '2026-01-01T00:00:00Z', 'completed', 'old question', 'legacy-1');
        INSERT INTO document_sets VALUES ('set-1', '2026-01-01T00:00:00Z');
        INSERT INTO documents VALUES ('doc-1', 'set-1', 'D1', 'sop.md', '2026-01-01T00:00:00Z',
            10, '["chunk one"]');
        """
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("DATA_DIR", str(data))
    monkeypatch.setenv("DATABASE_URL", "")
    get_settings.cache_clear()
    try:
        db.ensure_db()
        demo = db.get_or_create_demo_org()
        row = db.get_by_id("legacy-1", org_id=demo["id"])
        assert row is not None and row["is_public"] is True
        assert db.get_public_assessment("legacy-1")["question"] == "old question"
        docs = db.get_document_set("set-1", org_id=demo["id"])
        assert docs["documents"][0]["chunks"] == ["chunk one"]
    finally:
        get_settings.cache_clear()


# --- organizations --------------------------------------------------------------


def test_org_crud_and_unique_slugs(saas_db):
    with saas_db.session_scope() as s:
        a = saas_db.create_organization(s, name="Acme Fabrication")
        b = saas_db.create_organization(s, name="Acme Fabrication")
        demo_like = saas_db.create_organization(s, name="Demo")
    assert a.slug == "acme-fabrication"
    assert b.slug != a.slug and b.slug.startswith("acme-fabrication-")
    assert demo_like.slug != "demo"  # reserved for the demo workspace
    got = saas_db.get_organization(a.id)
    assert got["plan_tier"] == "free"
    assert got["monthly_assessment_limit"] == 3 and got["seat_limit"] == 1
    assert got["subscription_status"] == "active" and got["is_demo"] is False
    assert saas_db.get_organization("nope") is None


def test_assessment_crud_within_org(saas_db):
    a, _ = _two_orgs(saas_db)
    aid = _assessment(saas_db, a, company_name="Acme")
    assert saas_db.get_by_id(aid, org_id=a)["company_name"] == "Acme"
    assert [r["id"] for r in saas_db.list_assessments(org_id=a)] == [aid]
    assert saas_db.set_visibility(aid, org_id=a, is_public=False)["is_public"] is False
    assert saas_db.delete_assessment(aid, org_id=a) is True
    assert saas_db.get_by_id(aid, org_id=a) is None


def test_create_requires_org(saas_db):
    with pytest.raises(ValueError):
        saas_db.create_assessment(org_id="", question="q")
    with pytest.raises(ValueError):
        saas_db.create_document_set([], org_id="")


# --- strict isolation (repository) ---------------------------------------------


def test_org_b_cannot_read_or_change_org_a_assessments(saas_db):
    a, b = _two_orgs(saas_db)
    aid = _assessment(saas_db, a)
    assert saas_db.get_by_id(aid, org_id=b) is None
    assert saas_db.list_assessments(org_id=b) == []
    assert saas_db.set_visibility(aid, org_id=b, is_public=True) is None
    assert saas_db.delete_assessment(aid, org_id=b) is False
    saas_db.save_report(aid, {"x": 1}, org_id=b)  # scoped write is a no-op
    saas_db.update_status(aid, "failed", org_id=b)
    row = saas_db.get_by_id(aid, org_id=a)
    assert row["status"] == "completed" and row["report"] is None
    assert saas_db.count_assessments(org_id=a) == 1
    assert saas_db.count_assessments(org_id=b) == 0


def test_org_b_cannot_load_org_a_documents(saas_db):
    a, b = _two_orgs(saas_db)
    record = rag.ingest([("sop.md", SOP.encode())], org_id=a)
    assert saas_db.get_document_set(record["id"], org_id=a) is not None
    assert saas_db.get_document_set(record["id"], org_id=b) is None
    assert rag.load(record["id"], org_id=a).active
    with pytest.raises(rag.DocumentError) as exc:
        rag.load(record["id"], org_id=b)
    assert exc.value.status == 404


def test_public_lookup_respects_is_public(saas_db):
    a, _ = _two_orgs(saas_db)
    private = _assessment(saas_db, a, is_public=False)
    public = _assessment(saas_db, a, is_public=True)
    assert saas_db.get_public_assessment(private) is None
    assert saas_db.get_public_assessment(public)["id"] == public


# --- strict isolation (HTTP) -------------------------------------------------------


@pytest.fixture
def two_tenant_client(saas_env):
    """Client whose tenant is chosen per request via the X-Test-Org header."""
    from fastapi import Header

    a, b = _two_orgs(api.db)
    orgs = {"A": a, "B": b}

    def tenant(x_test_org: str = Header(default="A", alias="X-Test-Org")) -> TenantContext:
        return TenantContext(org_id=orgs[x_test_org], role="admin", via="session")

    api.app.dependency_overrides[get_tenant] = tenant
    try:
        with TestClient(api.app) as c:
            c.orgs = orgs
            yield c
    finally:
        api.app.dependency_overrides.pop(get_tenant, None)


def _run(c, org="A", **extra):
    body = {"question": "Triage maintenance work orders that miss SLA.", **extra}
    r = c.post("/api/assessments/stream", json=body, headers={"X-Test-Org": org})
    assert r.status_code == 200 and "event: complete" in r.text, r.text[:300]
    return r.headers.get("X-Assessment-Id") or r.text.split('"id": "', 1)[1].split('"', 1)[0]


def test_http_org_b_gets_404_for_org_a_assessment_doc_and_pilot(two_tenant_client):
    c = two_tenant_client
    up = c.post("/api/documents", files=[("files", ("sop.md", SOP.encode(), "text/markdown"))],
                headers={"X-Test-Org": "A"})
    assert up.status_code == 200
    set_id = up.json()["document_set_id"]
    aid = _run(c, "A", document_set_id=set_id)

    A, B = {"X-Test-Org": "A"}, {"X-Test-Org": "B"}
    assert c.get(f"/api/assessments/{aid}", headers=A).status_code == 200
    assert c.get(f"/api/assessments/{aid}/pilot.zip", headers=A).status_code == 200
    assert c.get(f"/api/documents/{set_id}", headers=A).status_code == 200

    assert c.get(f"/api/assessments/{aid}", headers=B).status_code == 404
    assert c.get(f"/api/assessments/{aid}/pilot.zip", headers=B).status_code == 404
    assert c.get(f"/api/documents/{set_id}", headers=B).status_code == 404
    assert c.get("/api/assessments", headers=B).json() == []
    assert c.patch(f"/api/assessments/{aid}/visibility", json={"is_public": True},
                   headers=B).status_code == 404
    assert c.delete(f"/api/assessments/{aid}", headers=B).status_code == 404
    # Org B cannot ground its own run on Org A's documents either.
    r = c.post("/api/assessments/stream", json={"question": "q", "document_set_id": set_id},
               headers=B)
    assert r.status_code == 422
    assert c.get(f"/api/assessments/{aid}", headers=A).status_code == 200


def test_http_share_links_only_for_public_assessments(two_tenant_client):
    c = two_tenant_client
    aid = _run(c, "A")
    # Real (non-demo) workspaces create private assessments by default.
    assert c.get(f"/api/reports/{aid}").status_code == 404
    assert c.get(f"/r/{aid}").status_code == 404
    on = c.patch(f"/api/assessments/{aid}/visibility", json={"is_public": True},
                 headers={"X-Test-Org": "A"})
    assert on.status_code == 200 and on.json()["is_public"] is True
    assert c.get(f"/api/reports/{aid}").status_code == 200
    assert c.get(f"/r/{aid}").status_code == 200
    c.patch(f"/api/assessments/{aid}/visibility", json={"is_public": False},
            headers={"X-Test-Org": "A"})
    assert c.get(f"/api/reports/{aid}").status_code == 404


def test_http_delete_removes_assessment_and_pilot(two_tenant_client):
    c = two_tenant_client
    aid = _run(c, "A")
    from app.services.pilot_package import pilot_zip_path

    assert pilot_zip_path(aid).is_file()
    assert c.delete(f"/api/assessments/{aid}", headers={"X-Test-Org": "A"}).status_code == 200
    assert not pilot_zip_path(aid).is_file()
    assert c.get(f"/api/assessments/{aid}", headers={"X-Test-Org": "A"}).status_code == 404


def test_demo_token_runs_land_in_demo_org_and_are_public(saas_env, monkeypatch):
    monkeypatch.setenv("DEMO_TOKEN", "tok")
    get_settings.cache_clear()
    with TestClient(api.app) as c:
        r = c.post("/api/assessments/stream", json={"question": "q"}, headers={"X-Demo-Token": "tok"})
        assert r.status_code == 200
        aid = r.text.split('"id": "', 1)[1].split('"', 1)[0]
        demo = api.db.get_or_create_demo_org()
        assert api.db.get_by_id(aid, org_id=demo["id"])["is_public"] is True
        assert c.get(f"/api/reports/{aid}").status_code == 200
        assert c.get("/api/assessments").status_code == 401
