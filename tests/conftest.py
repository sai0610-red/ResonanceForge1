"""Shared fixtures for the multi-tenant / SaaS tests.

Existing test modules keep their own fixtures; nothing here is autouse.

Set RF_TEST_DATABASE_URL (e.g. postgresql://rf@localhost:5432/rf_test) to run the
fixtures below against PostgreSQL instead of a throwaway SQLite file. The schema is
dropped and re-migrated for every test, so point it at a scratch database.
"""

from __future__ import annotations

import os

import pytest

from app.core.config import get_settings
from app.models.schemas import (
    AgentRole,
    ArchitectureResult,
    CodeGenerationResult,
    CritiqueResult,
    DiagnosisResult,
    ReadinessScore,
    ResonanceReport,
)

PG_URL = os.getenv("RF_TEST_DATABASE_URL", "").strip()

FAKE_CODE = (
    "from typing import TypedDict\n"
    "from langgraph.graph import StateGraph, START, END\n\n"
    "class S(TypedDict):\n    x: int\n\n"
    "def a(state: S) -> S:\n    \"\"\"Node.\"\"\"\n    return state\n\n"
    "g = StateGraph(S)\ng.add_node('a', a)\ng.add_edge(START, 'a')\ng.add_edge('a', END)\n"
    "app = g.compile()\n"
)


def fake_diagnosis():
    s = ReadinessScore(score=5, reason="fake")
    return DiagnosisResult(
        access=s, adapt=s, adopt=s, overall_readiness="Medium",
        top_gaps=["g1", "g2", "g3"], summary="fake summary",
    )


def fake_architecture():
    return ArchitectureResult(
        recommended_agents=[AgentRole(name="Triage", responsibility="triage")],
        high_level_flow=["a"], rationale="r", estimated_complexity="Low",
    )


def fake_code():
    return CodeGenerationResult(code=FAKE_CODE, explanation="e")


def fake_critique():
    return CritiqueResult(
        strengths=["s"], weaknesses=["w"], risks=["r"], recommendations=["x"],
        final_verdict="Needs work",
    )


def _reset_postgres(url: str) -> None:
    from sqlalchemy import create_engine, text

    from app.core.config import Settings

    engine = create_engine(Settings(DATABASE_URL=url).resolved_database_url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()


@pytest.fixture
def saas_db(tmp_path, monkeypatch):
    """Fresh, migrated database (SQLite file, or PostgreSQL when RF_TEST_DATABASE_URL is set)."""
    from app import db

    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    if PG_URL:
        _reset_postgres(PG_URL)
        monkeypatch.setenv("DATABASE_URL", PG_URL)
    else:
        monkeypatch.setenv("DATABASE_URL", "")
    get_settings.cache_clear()
    db.ensure_db()
    yield db
    get_settings.cache_clear()


@pytest.fixture
def fake_agents(monkeypatch):
    """Replace the four LLM agents (and the sync graph) with instant fakes."""
    import app.api as api

    calls = {"llm": 0}

    def fake(result_fn):
        def _f(**_kwargs):
            calls["llm"] += 1
            return result_fn()
        return _f

    monkeypatch.setattr(api, "run_diagnostician", fake(fake_diagnosis))
    monkeypatch.setattr(api, "run_architect", fake(fake_architecture))
    monkeypatch.setattr(api, "run_code_generator", fake(fake_code))
    monkeypatch.setattr(api, "run_critic", fake(fake_critique))

    def fake_run_assessment(question, **_kwargs):
        calls["llm"] += 1
        return ResonanceReport(
            user_question=question, diagnosis=fake_diagnosis(), architecture=fake_architecture(),
            generated_code=fake_code(), critique=fake_critique(),
        )

    monkeypatch.setattr(api, "run_assessment", fake_run_assessment)
    return calls


@pytest.fixture
def saas_env(saas_db, monkeypatch, fake_agents):
    """App env for SaaS tests: no demo token, no anonymous mode, generous rate limits."""
    import app.api as api

    monkeypatch.setenv("DEMO_TOKEN", "")
    monkeypatch.setenv("ALLOW_ANONYMOUS_DEMO", "false")
    monkeypatch.setenv("GROQ_API_KEY", "test-key-not-real")
    monkeypatch.setenv("RATE_LIMIT_PER_HOUR", "1000")
    monkeypatch.setenv("UPLOAD_RATE_LIMIT_PER_HOUR", "1000")
    monkeypatch.setenv("AUTH_RATE_LIMIT_PER_15MIN", "1000")
    monkeypatch.setenv("ENV", "development")
    get_settings.cache_clear()
    api.rate_limiter.reset()
    api.upload_limiter.reset()
    api.auth_limiter.reset()
    yield fake_agents
    get_settings.cache_clear()


@pytest.fixture
def saas_client(saas_env):
    """TestClient on the SaaS env. Helpers below use explicit bearer headers, not cookies."""
    from fastapi.testclient import TestClient

    import app.api as api

    with TestClient(api.app) as c:
        yield c


def signup(client, email: str, password: str = "correct-horse-1", plan: str = "team",
           **extra) -> dict:
    """Sign up and return {"token", "headers", "org_id", "user_id", ...}; clears cookies.

    New workspaces start on Free. `plan` (default "team") is then set directly in the
    database so team / API key tests are not tripped by Free-plan limits; billing tests
    pass plan="free" or drive upgrades through the Stripe webhook instead.
    """
    from app import billing

    r = client.post("/api/auth/signup", json={"email": email, "password": password, **extra})
    assert r.status_code == 201, r.text
    data = r.json()
    if plan != "free":
        billing.set_org_plan(data["orgs"][0]["id"], plan)
    client.cookies.clear()
    data["headers"] = {"Authorization": f"Bearer {data['token']}"}
    data["org_id"] = data["orgs"][0]["id"]
    data["user_id"] = data["user"]["id"]
    return data


def invite_and_join(client, owner: dict, email: str, role: str) -> dict:
    """Owner invites `email` as `role`; the invitee accepts (new account). Returns its session."""
    r = client.post(f"/api/orgs/{owner['org_id']}/invites", json={"email": email, "role": role},
                    headers=owner["headers"])
    assert r.status_code == 201, r.text
    acc = client.post("/api/invites/accept",
                      json={"token": r.json()["token"], "password": "invitee-pass-1"})
    assert acc.status_code == 200, acc.text
    client.cookies.clear()
    data = acc.json()
    data["headers"] = {"Authorization": f"Bearer {data['token']}", "X-Org-Id": owner["org_id"]}
    data["user_id"] = data["user"]["id"]
    return data
