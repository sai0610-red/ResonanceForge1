"""Persistence for ResonanceForge: SQLAlchemy 2.0 over PostgreSQL (prod) or SQLite (dev/CI).

Tenant isolation lives here. Every function that touches customer data takes an
`org_id` and filters on it, so a caller cannot read or change another org's rows by
guessing an id. The only unscoped read is `get_public_assessment`, which returns a
row only when its owner marked it public (share links).

Schema changes go through Alembic (alembic/versions). `ensure_db()` runs
`alembic upgrade head` on the configured database; the API calls it at startup.
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone  # noqa: F401  (re-exported for tests)
from pathlib import Path
from typing import Any, Iterator, Optional

from sqlalchemy import create_engine, delete, event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import ROOT, get_settings
from app.db_models import (
    DEMO_ORG_SLUG,
    Assessment,
    Document,
    DocumentSet,
    Organization,
)

DB_FILENAME = "resonanceforge.db"
ALEMBIC_INI = ROOT / "alembic.ini"
# Arbitrary constant for pg_advisory_xact_lock so concurrent app instances do not
# race each other through `alembic upgrade head` at startup.
_MIGRATION_LOCK_KEY = 7_401_220_611

_lock = threading.RLock()
_engine: Optional[Engine] = None
_engine_url: Optional[str] = None
_sessionmaker: Optional[sessionmaker] = None
# URL that ensure_db() last migrated (None = not yet).
_initialized: Optional[str] = None


# --- engine / session -------------------------------------------------------


def get_data_dir() -> Path:
    """DATA_DIR from settings (default ./data under the project root)."""
    return get_settings().data_path


def get_db_path() -> Path:
    """SQLite file path used when DATABASE_URL is not set."""
    return get_data_dir() / DB_FILENAME


def database_url() -> str:
    return get_settings().resolved_database_url


def is_sqlite(url: Optional[str] = None) -> bool:
    return (url or database_url()).startswith("sqlite")


def _sqlite_pragmas(dbapi_conn, _record) -> None:
    """WAL + a busy timeout so a backup or a second reader does not error immediately."""
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA busy_timeout=5000")
    cur.execute("PRAGMA synchronous=NORMAL")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.close()


def get_engine() -> Engine:
    """Engine for the current DATABASE_URL (rebuilt when the URL changes, e.g. in tests)."""
    global _engine, _engine_url, _sessionmaker
    url = database_url()
    with _lock:
        if _engine is not None and _engine_url == url:
            return _engine
        if _engine is not None:
            _engine.dispose()
        if is_sqlite(url):
            get_db_path().parent.mkdir(parents=True, exist_ok=True)
            engine = create_engine(
                url, connect_args={"check_same_thread": False, "timeout": 30}, future=True
            )
            event.listen(engine, "connect", _sqlite_pragmas)
        else:
            engine = create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=10)
        _engine, _engine_url = engine, url
        _sessionmaker = sessionmaker(bind=engine, expire_on_commit=False, future=True)
        return engine


def _alembic_config():
    from alembic.config import Config

    cfg = Config(str(ALEMBIC_INI))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.attributes["skip_logging_config"] = True
    return cfg


def run_migrations(revision: str = "head") -> None:
    """`alembic upgrade <revision>` on the configured database."""
    from alembic import command

    engine = get_engine()
    cfg = _alembic_config()
    with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _MIGRATION_LOCK_KEY})
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, revision)


def ensure_db() -> None:
    """Create / migrate the schema to the latest Alembic revision (idempotent)."""
    global _initialized
    url = database_url()
    with _lock:
        run_migrations("head")
        _initialized = url


@contextmanager
def session_scope() -> Iterator[Session]:
    """One transaction: commit on success, roll back on any exception."""
    if _initialized != database_url():
        ensure_db()
    get_engine()
    assert _sessionmaker is not None
    session = _sessionmaker()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def ping() -> bool:
    """Health probe: True when a trivial SELECT 1 succeeds."""
    try:
        with get_engine().connect() as conn:
            return conn.execute(text("SELECT 1")).scalar() == 1
    except Exception:
        return False


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def new_id() -> str:
    return str(uuid.uuid4())


_new_id = new_id


# --- organizations ----------------------------------------------------------

_SLUG_RE = re.compile(r"[^a-z0-9]+")
RESERVED_SLUGS = {DEMO_ORG_SLUG, "api", "app", "admin", "static", "login", "signup", "billing"}


def slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", (name or "").lower()).strip("-")[:60]
    return slug or "workspace"


def org_to_dict(org: Organization) -> dict[str, Any]:
    return {
        "id": org.id,
        "name": org.name,
        "slug": org.slug,
        "plan_tier": org.plan_tier,
        "subscription_status": org.subscription_status,
        "monthly_assessment_limit": org.monthly_assessment_limit,
        "seat_limit": org.seat_limit,
        "stripe_customer_id": org.stripe_customer_id,
        "stripe_subscription_id": org.stripe_subscription_id,
        "is_demo": org.slug == DEMO_ORG_SLUG,
        "created_at": org.created_at.isoformat().replace("+00:00", "Z") if org.created_at else None,
    }


def _unique_slug(session: Session, name: str) -> str:
    base = slugify(name)
    candidate = base if base not in RESERVED_SLUGS else f"{base}-ws"
    while session.scalar(select(Organization.id).where(Organization.slug == candidate)):
        candidate = f"{base}-{uuid.uuid4().hex[:6]}"
    return candidate


def create_organization(
    session: Session,
    *,
    name: str,
    slug: Optional[str] = None,
    plan_tier: str = "free",
    monthly_assessment_limit: int = 3,
    seat_limit: int = 1,
) -> Organization:
    """Insert an organization in the caller's session (flushed, not committed)."""
    org = Organization(
        id=new_id(),
        name=(name or "").strip()[:200] or "Workspace",
        slug=slug or _unique_slug(session, name),
        plan_tier=plan_tier,
        subscription_status="active",
        monthly_assessment_limit=monthly_assessment_limit,
        seat_limit=seat_limit,
    )
    session.add(org)
    session.flush()
    return org


def get_organization(org_id: str) -> Optional[dict[str, Any]]:
    with session_scope() as s:
        org = s.get(Organization, org_id)
        return org_to_dict(org) if org else None


def get_or_create_demo_org() -> dict[str, Any]:
    """The workspace that X-Demo-Token (and open local dev mode) maps to."""
    with session_scope() as s:
        org = s.scalar(select(Organization).where(Organization.slug == DEMO_ORG_SLUG))
        if org:
            return org_to_dict(org)
    try:
        with session_scope() as s:
            org = create_organization(s, name="Demo workspace", slug=DEMO_ORG_SLUG)
            return org_to_dict(org)
    except IntegrityError:  # another request created it first
        with session_scope() as s:
            org = s.scalar(select(Organization).where(Organization.slug == DEMO_ORG_SLUG))
            return org_to_dict(org)


# --- assessments (always org-scoped) ---------------------------------------


def _checklist_to_json(checklist: Any) -> Optional[str]:
    if checklist is None:
        return None
    if hasattr(checklist, "__iter__") and not isinstance(checklist, (str, bytes, dict)):
        payload = []
        for item in checklist:
            if hasattr(item, "model_dump"):
                payload.append(item.model_dump())
            elif isinstance(item, dict):
                payload.append(item)
            else:
                payload.append({"question_id": str(item), "value": 0})
        return json.dumps(payload)
    return json.dumps(checklist)


def create_assessment(
    *,
    org_id: str,
    question: str,
    company_name: Optional[str] = None,
    industry: Optional[str] = None,
    company_size: Optional[str] = None,
    role_title: Optional[str] = None,
    primary_systems: Optional[str] = None,
    constraints: Optional[str] = None,
    success_metric: Optional[str] = None,
    checklist: Optional[list] = None,
    status: str = "pending",
    document_set_id: Optional[str] = None,
    is_public: bool = True,
    created_by: Optional[str] = None,
) -> str:
    """Insert a new assessment row for `org_id`; return its id (also its share token)."""
    if not org_id:
        raise ValueError("org_id is required")
    assessment_id = new_id()
    with session_scope() as s:
        s.add(
            Assessment(
                id=assessment_id,
                org_id=org_id,
                created_by=created_by,
                is_public=bool(is_public),
                created_at=_utc_now_iso(),
                status=status,
                company_name=company_name,
                industry=industry,
                company_size=company_size,
                role_title=role_title,
                primary_systems=primary_systems,
                constraints=constraints,
                success_metric=success_metric,
                question=question,
                share_token=assessment_id,
                checklist_json=_checklist_to_json(checklist),
                document_set_id=document_set_id,
            )
        )
    return assessment_id


def _scoped(stmt, org_id: Optional[str]):
    return stmt if org_id is None else stmt.where(Assessment.org_id == org_id)


def update_status(
    assessment_id: str, status: str, error: Optional[str] = None, *, org_id: Optional[str] = None
) -> None:
    """Internal: used by the request that created the row (org_id narrows it further)."""
    with session_scope() as s:
        row = s.scalar(_scoped(select(Assessment).where(Assessment.id == assessment_id), org_id))
        if row:
            row.status = status
            row.error = error


def save_report(assessment_id: str, report: Any, *, org_id: Optional[str] = None) -> None:
    """Persist completed report JSON and mark status=completed."""
    if hasattr(report, "model_dump"):
        payload = report.model_dump()
    elif isinstance(report, dict):
        payload = report
    else:
        payload = json.loads(str(report))
    with session_scope() as s:
        row = s.scalar(_scoped(select(Assessment).where(Assessment.id == assessment_id), org_id))
        if row:
            row.status = "completed"
            row.report_json = json.dumps(payload)
            row.error = None


def get_by_id(assessment_id: str, *, org_id: str) -> Optional[dict[str, Any]]:
    """Full row for `assessment_id` only if it belongs to `org_id`."""
    if not org_id:
        return None
    with session_scope() as s:
        row = s.scalar(
            select(Assessment).where(Assessment.id == assessment_id, Assessment.org_id == org_id)
        )
        return _row_to_dict(row) if row else None


def get_public_assessment(assessment_id: str) -> Optional[dict[str, Any]]:
    """Share links: the row only when its owner has it marked public."""
    with session_scope() as s:
        row = s.scalar(
            select(Assessment).where(Assessment.id == assessment_id, Assessment.is_public.is_(True))
        )
        return _row_to_dict(row) if row else None


def list_assessments(*, org_id: str, limit: int = 50) -> list[dict[str, Any]]:
    with session_scope() as s:
        rows = s.scalars(
            select(Assessment)
            .where(Assessment.org_id == org_id)
            .order_by(Assessment.created_at.desc(), Assessment.id)
            .limit(limit)
        ).all()
        return [_row_to_summary(r) for r in rows]


def set_visibility(assessment_id: str, *, org_id: str, is_public: bool) -> Optional[dict[str, Any]]:
    with session_scope() as s:
        row = s.scalar(
            select(Assessment).where(Assessment.id == assessment_id, Assessment.org_id == org_id)
        )
        if row is None:
            return None
        row.is_public = bool(is_public)
        return _row_to_dict(row)


def delete_assessment(assessment_id: str, *, org_id: str) -> bool:
    with session_scope() as s:
        result = s.execute(
            delete(Assessment).where(Assessment.id == assessment_id, Assessment.org_id == org_id)
        )
        return (result.rowcount or 0) > 0


def count_assessments(*, org_id: str) -> int:
    from sqlalchemy import func

    with session_scope() as s:
        return int(
            s.scalar(select(func.count()).select_from(Assessment).where(Assessment.org_id == org_id))
            or 0
        )


def _row_to_dict(row: Assessment) -> dict[str, Any]:
    data = {
        "id": row.id,
        "org_id": row.org_id,
        "created_by": row.created_by,
        "is_public": bool(row.is_public),
        "created_at": row.created_at,
        "status": row.status,
        "company_name": row.company_name,
        "industry": row.industry,
        "company_size": row.company_size,
        "role_title": row.role_title,
        "primary_systems": row.primary_systems,
        "constraints": row.constraints,
        "success_metric": row.success_metric,
        "question": row.question,
        "report_json": row.report_json,
        "error": row.error,
        "share_token": row.share_token,
        "checklist_json": row.checklist_json,
        "document_set_id": row.document_set_id,
    }
    data["report"] = _loads(row.report_json)
    data["checklist"] = _loads(row.checklist_json)
    return data


def _loads(raw: Optional[str]) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def _row_to_summary(row: Assessment) -> dict[str, Any]:
    question = row.question or ""
    preview = question if len(question) <= 120 else question[:117] + "..."
    report = _loads(row.report_json) or {}
    return {
        "id": row.id,
        "created_at": row.created_at,
        "status": row.status,
        "company_name": row.company_name,
        "industry": row.industry,
        "company_size": row.company_size,
        "question_preview": preview,
        "overall_readiness": (report.get("diagnosis") or {}).get("overall_readiness"),
        "verdict": (report.get("critique") or {}).get("final_verdict"),
        "is_public": bool(row.is_public),
    }


# --- customer documents (RAG), org-scoped -----------------------------------


def create_document_set(documents: list[dict[str, Any]], *, org_id: str) -> dict[str, Any]:
    """Store extracted documents as one set owned by `org_id`.

    Each item: filename, text, chunks (list[str]).
    Returns {"id", "created_at", "documents": [{label, filename, char_count, chunks}]}.
    """
    if not org_id:
        raise ValueError("org_id is required")
    set_id = new_id()
    created_at = _utc_now_iso()
    out = []
    with session_scope() as s:
        s.add(DocumentSet(id=set_id, org_id=org_id, created_at=created_at))
        s.flush()
        for i, doc in enumerate(documents, 1):
            label = f"D{i}"
            chunks = list(doc["chunks"])
            s.add(
                Document(
                    id=new_id(),
                    set_id=set_id,
                    org_id=org_id,
                    label=label,
                    filename=doc["filename"],
                    created_at=created_at,
                    char_count=len(doc["text"]),
                    chunks_json=json.dumps(chunks),
                )
            )
            out.append(
                {
                    "label": label,
                    "filename": doc["filename"],
                    "char_count": len(doc["text"]),
                    "chunks": len(chunks),
                }
            )
    return {"id": set_id, "created_at": created_at, "documents": out}


def get_document_set(set_id: str, *, org_id: str) -> Optional[dict[str, Any]]:
    """{"id", "created_at", "documents": [{label, filename, char_count, chunks}]} for `org_id`.

    `chunks` is the list of chunk texts. None when the set does not exist or belongs
    to another org (callers cannot tell the two apart).
    """
    if not org_id:
        return None
    with session_scope() as s:
        row = s.scalar(
            select(DocumentSet).where(DocumentSet.id == set_id, DocumentSet.org_id == org_id)
        )
        if row is None:
            return None
        docs = s.scalars(
            select(Document).where(Document.set_id == set_id, Document.org_id == org_id)
        ).all()
        docs = sorted(docs, key=lambda d: int(d.label[1:]) if d.label[1:].isdigit() else 0)
        return {
            "id": row.id,
            "created_at": row.created_at,
            "documents": [
                {
                    "label": d.label,
                    "filename": d.filename,
                    "char_count": d.char_count,
                    "chunks": json.loads(d.chunks_json),
                }
                for d in docs
            ],
        }
