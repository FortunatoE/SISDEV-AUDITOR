"""Flask API deployed by Vercel.

Uploads are registered as jobs in Neon. The HTTP request only starts a durable
Vercel Workflow; parsing and persistence happen later in resumable batches.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from flask import Flask, g, jsonify, request, send_from_directory, session
from werkzeug.exceptions import HTTPException, RequestEntityTooLarge
from werkzeug.utils import secure_filename


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from auditor import database as database_module
from auditor.database import REQUIRED_IMPORT_SOURCES, connect
from auditor.engine import (
    dashboard_v2,
    lot_timeline,
    lot_trace_options,
    page_records_v2,
    regularization_document_detail,
    regularization_export_rows,
    rt_preference_options,
    set_preferred_rt,
    validation_rows,
)
from auditor.exporting import csv_bytes, xlsx_bytes
from auditor.file_validation import validate_ooxml_archive
from auditor.normalization import key, text
from auditor.security import (
    PROFILES,
    authenticate,
    create_session,
    create_user,
    ensure_bootstrap_admin,
    has_permission,
    hash_password,
    normalize_email,
    public_user,
    record_audit,
    revoke_session,
    UserInputError,
    scope_values,
    validate_session,
)
STATIC = ROOT / "src" / "web"
ALLOWED_SOURCES = set(REQUIRED_IMPORT_SOURCES)
FINISHED_JOB_STATUSES = {"COMPLETED", "COMPLETED_WITH_WARNINGS"}
ACTIVE_BATCH_STATUSES = {"OPEN", "IMPORTING", "RECONCILIATION_STARTING", "RECONCILING"}
MAPPING_TYPES = {
    "material_product",
    "property_cnpj",
    "cnpj_center_ure",
    "manufacturer_lot",
    "reconciliation_rule",
}
STATUS_LABELS = {
    "STARTING": "Aguardando",
    "QUEUED": "Aguardando",
    "PROCESSING": "Processando",
    "COMPLETED": "Concluído",
    "COMPLETED_WITH_WARNINGS": "Concluído com alertas",
    "FAILED": "Falhou",
    "SUPERSEDED": "Substituído",
}
EXPORTABLE_PAGES = {
    "pending", "regularization", "analysis", "invoices", "recipes", "movements",
    "stocks", "reports", "history", "materials", "lots", "units",
    "movement_types", "units_measure", "logs", "rules",
}

OLE_WORKBOOK_SIGNATURE = bytes.fromhex("D0CF11E0")


def _spreadsheet_upload_error(stream: Any, extension: str) -> str | None:
    """Validate Excel content by signature, not only by the file suffix.

    Agrotis exports OOXML workbooks with the legacy ``.xls`` filename. Those
    files are valid Excel workbooks and must follow the same ZIP/macro checks
    as a regular ``.xlsx`` upload.
    """

    header = stream.read(8)
    stream.seek(0)
    is_ooxml = header.startswith(b"PK")
    is_ole = header.startswith(OLE_WORKBOOK_SIGNATURE)
    if extension == ".xlsx" and not is_ooxml:
        return "O conteúdo enviado não é uma planilha XLSX válida."
    if extension == ".xls" and not (is_ole or is_ooxml):
        return "O conteúdo enviado não é uma planilha XLS válida."
    if not is_ooxml:
        return None

    return validate_ooxml_archive(stream)

app = Flask(__name__)
_configured_secret = os.getenv("SISDEV_SECRET_KEY") or os.getenv("SECRET_KEY")
_runtime_environment = str(os.getenv("SISDEV_ENV") or "").strip().lower()
if (os.getenv("VERCEL") or _runtime_environment in {"production", "staging"}) and not _configured_secret:
    raise RuntimeError("SISDEV_SECRET_KEY não configurada no ambiente de produção.")
# Development/test sessions may use an ephemeral key, but never a public,
# predictable fallback that could be used to forge Flask cookies.
app.secret_key = _configured_secret or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_NAME="sisdev_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=bool(os.getenv("VERCEL")) or _runtime_environment in {"production", "staging"},
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=8 * 60 * 60,
)
# Multipart uploads cross the Vercel Function request body. The operational
# files are currently <=2.22 MB, so keep an explicit margin below the platform
# limit; larger future files must use Blob client uploads.
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024

PUBLIC_ENDPOINTS = {"health", "auth_login"}
ENDPOINT_PERMISSIONS = {
    "post_rt_preference": "manage_mappings",
    "upload_data": "import",
    "start_import_job": "import",
    "retry_import_job": "import",
    "import_health": "import",
    "reconcile_completed_sources": "reconcile",
    "export": "export",
    "list_users": "manage_users",
    "create_app_user": "manage_users",
    "update_app_user": "manage_users",
    "delete_app_user": "manage_users",
    "create_backup": "manage_backup",
    "test_restore_backup": "manage_backup",
    "restore_backup": "manage_backup",
    "storage_overview": "manage_backup",
    "update_storage_policy": "manage_backup",
    "archive_import_run": "manage_backup",
    "record_pending_action": "treat_pending",
    "record_regularization_decision": "treat_pending",
    "list_mappings": "view_mappings",
}

# Per-user limits are persisted in Postgres so they apply across concurrent
# Vercel instances. The window is deliberately short and protects costly
# operations rather than ordinary read navigation.
RATE_LIMIT_POLICIES = {
    "upload_data": (8, 60),
    "start_import_job": (20, 60),
    "retry_import_job": (10, 60),
    "reconcile_completed_sources": (5, 60),
    "export": (30, 60),
    "create_backup": (5, 300),
    "test_restore_backup": (10, 300),
    "restore_backup": (3, 300),
    "archive_import_run": (5, 300),
    "create_app_user": (20, 300),
    "update_app_user": (30, 300),
    "delete_app_user": (10, 300),
}


def _client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "").split(",", 1)[0].strip()
    return forwarded or request.remote_addr or ""


def _current_user() -> dict[str, Any] | None:
    return getattr(g, "current_user", None)


def _audit(
    action: str,
    module: str,
    result: str = "SUCCESS",
    *,
    critical: bool = True,
    **kwargs: Any,
) -> bool:
    """Record an authenticated action and optionally tolerate log outages.

    Critical mutations remain fail-closed. Read/export operations may choose a
    best-effort audit so a secondary logging failure does not discard a valid
    response that has already been generated.
    """

    actor = _current_user()
    if app.testing and app.config.get("AUTH_DISABLED"):
        actor = None
    try:
        record_audit(
            user=actor, action=action, module=module, result=result,
            ip_address=_client_ip(), **kwargs,
        )
        return True
    except Exception:
        app.logger.exception(
            "Audit logging failed action=%s module=%s critical=%s",
            action,
            module,
            critical,
        )
        if critical:
            raise
        return False


def _configuration_snapshot() -> bytes:
    connection = connect()
    try:
        payload = {
            "version": 1,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "app_settings": [dict(row) for row in connection.execute("SELECT * FROM app_settings ORDER BY key")],
            "reconciliation_mappings": [dict(row) for row in connection.execute("SELECT * FROM reconciliation_mappings ORDER BY mapping_type,source_value")],
        }
    finally:
        connection.close()
    return json.dumps(payload, ensure_ascii=False, default=str, separators=(",", ":")).encode("utf-8")


def _store_private_backup(content: bytes, name: str) -> str:
    if os.getenv("BLOB_READ_WRITE_TOKEN"):
        from vercel.blob import BlobClient

        with BlobClient() as client:
            blob = client.put(
                f"sisdev/backups/{name}", content, access="private",
                add_random_suffix=True, content_type="application/json",
            )
        return blob.pathname
    target = ROOT / "banco" / "backups" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    return "local:" + str(target)


def _read_private_backup(storage_path: str) -> bytes:
    if storage_path.startswith("local:"):
        target = Path(storage_path[6:]).resolve()
        allowed = (ROOT / "banco" / "backups").resolve()
        target.relative_to(allowed)
        return target.read_bytes()
    from vercel.blob import BlobClient

    with BlobClient() as client:
        return bytes(client.get(storage_path, access="private"))


RUN_DATA_TABLES = (
    "source_records",
    "expected_movements",
    "actual_movements",
    "reconciliations",
    "audit_issues",
    "document_decisions",
)


def _storage_keep_recent_runs(connection: Any) -> int:
    row = connection.execute(
        "SELECT value FROM app_settings WHERE key='storage_keep_recent_runs'"
    ).fetchone()
    try:
        return max(1, min(20, int(row["value"] if row else 3)))
    except (TypeError, ValueError):
        return 3


def _run_row_counts(connection: Any) -> tuple[dict[int, dict[str, int]], dict[str, int]]:
    per_run: dict[int, dict[str, int]] = {}
    totals: dict[str, int] = {}
    for table in RUN_DATA_TABLES:
        total = int(connection.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])
        totals[table] = total
        for row in connection.execute(
            f"SELECT run_id,COUNT(*) AS n FROM {table} GROUP BY run_id"
        ):
            per_run.setdefault(int(row["run_id"]), {})[table] = int(row["n"])
    return per_run, totals


def _storage_snapshot(connection: Any) -> dict[str, Any]:
    per_run, table_counts = _run_row_counts(connection)
    table_bytes: dict[str, int] = {}
    if connection.postgres:
        database_bytes = int(connection.execute(
            "SELECT pg_database_size(current_database()) AS size"
        ).fetchone()["size"])
        for table in RUN_DATA_TABLES:
            table_bytes[table] = int(connection.execute(
                "SELECT pg_total_relation_size(?::regclass) AS size", (table,)
            ).fetchone()["size"])
    else:
        database_bytes = (
            database_module.DB_PATH.stat().st_size if database_module.DB_PATH.exists() else 0
        )
        total_rows = sum(table_counts.values()) or 1
        table_bytes = {
            table: round(database_bytes * count / total_rows)
            for table, count in table_counts.items()
        }

    capacity_bytes = max(
        1,
        int(os.getenv("SISDEV_NEON_STORAGE_LIMIT_BYTES", str(512 * 1024 * 1024))),
    )
    usage_percent = round(database_bytes * 100 / capacity_bytes, 1)
    if usage_percent >= 95:
        level = "CRITICO"
    elif usage_percent >= 85:
        level = "ALTO"
    elif usage_percent >= 70:
        level = "ATENCAO"
    else:
        level = "SAUDAVEL"

    keep_recent = _storage_keep_recent_runs(connection)
    protected_rows = connection.execute(
        "SELECT id FROM import_runs WHERE status<>'ARCHIVED' ORDER BY id DESC LIMIT ?",
        (keep_recent,),
    ).fetchall()
    protected_ids = {int(row["id"]) for row in protected_rows}
    runs = connection.execute(
        """SELECT r.*,a.status AS archive_status,a.retained_originals,
                  a.released_rows,a.created_at AS archived_at
           FROM import_runs r
           LEFT JOIN run_archives a ON a.run_id=r.id
           ORDER BY r.id DESC"""
    ).fetchall()
    cycle_rows = []
    for run in runs:
        run_id = int(run["id"])
        counts = per_run.get(run_id, {})
        estimated_bytes = sum(
            round(table_bytes[table] * counts.get(table, 0) / table_counts[table])
            for table in RUN_DATA_TABLES
            if table_counts.get(table)
        )
        cycle_rows.append({
            "id": run_id,
            "status": run["status"],
            "started_at": _json_value(run["started_at"]),
            "finished_at": _json_value(run["finished_at"]),
            "archive_status": run.get("archive_status"),
            "protected": run_id in protected_ids or run["status"] != "SUCCESS",
            "record_count": sum(counts.values()),
            "source_records": counts.get("source_records", 0),
            "estimated_bytes": estimated_bytes,
            "retained_originals": int(run.get("retained_originals") or 0),
            "released_rows": int(run.get("released_rows") or 0),
        })
    return {
        "database_bytes": database_bytes,
        "capacity_bytes": capacity_bytes,
        "available_bytes": max(0, capacity_bytes - database_bytes),
        "usage_percent": usage_percent,
        "level": level,
        "keep_recent_runs": keep_recent,
        "operational_bytes": sum(table_bytes.values()),
        "cycles": cycle_rows,
    }


def _scoped_filters(values: dict[str, Any]) -> dict[str, Any]:
    result = dict(values)
    user = _current_user()
    if not user or user.get("profile") == "ADMINISTRADOR":
        return result
    centers = sorted(set(scope_values(user, "CENTER") + scope_values(user, "UNIT")))
    properties = sorted(set(scope_values(user, "PROPERTY")))
    requested_center = str(result.get("center") or "").strip()
    if requested_center and requested_center not in centers:
        raise PermissionError("Centro fora do escopo autorizado.")
    # Operational rows are directly attributable to a center. Property-only
    # access must therefore fail closed for these rows; property filtering is
    # applied separately only where a recipe carries a proven property link.
    if centers:
        result["allowed_centers"] = centers
    else:
        result["allowed_centers"] = []
    if properties:
        result["allowed_properties"] = properties
    else:
        result["allowed_properties"] = []
    result["actor_user_id"] = int(user["id"])
    return result


def _is_admin(user: dict[str, Any] | None = None) -> bool:
    actor = user or _current_user()
    return bool(actor and actor.get("profile") == "ADMINISTRADOR")


def _owner_condition(*, alias: str = "") -> tuple[str, list[Any]]:
    """Return a fail-closed owner predicate for user-created orchestration rows."""

    if _is_admin():
        return "", []
    actor = _current_user()
    prefix = f"{alias}." if alias else ""
    return f" AND {prefix}created_by=?", [int(actor["id"])]


def _scope_snapshot(user: dict[str, Any]) -> tuple[int, str | None, str | None]:
    if user.get("profile") == "ADMINISTRADOR":
        return int(user["id"]), None, None
    centers = sorted(set(scope_values(user, "CENTER") + scope_values(user, "UNIT")))
    properties = sorted(set(scope_values(user, "PROPERTY")))
    return (
        int(user["id"]),
        json.dumps(centers, ensure_ascii=False),
        json.dumps(properties, ensure_ascii=False),
    )


def _enforce_api_rate_limit(endpoint: str) -> tuple[Any, int, dict[str, str]] | None:
    policy = RATE_LIMIT_POLICIES.get(endpoint)
    if policy is None:
        return None
    limit, window_seconds = policy
    now = datetime.now(timezone.utc)
    window_start = now - timedelta(seconds=window_seconds)
    retention_start = now - timedelta(days=1)
    connection = connect()
    try:
        start_value = window_start if connection.postgres else window_start.strftime("%Y-%m-%d %H:%M:%S")
        retention_value = retention_start if connection.postgres else retention_start.strftime("%Y-%m-%d %H:%M:%S")
        connection.execute("DELETE FROM api_rate_events WHERE created_at<?", (retention_value,))
        count = int(connection.execute(
            """SELECT COUNT(*) n FROM api_rate_events
               WHERE user_id=? AND endpoint=? AND created_at>=?""",
            (int(_current_user()["id"]), endpoint, start_value),
        ).fetchone()["n"] or 0)
        if count >= limit:
            connection.commit()
            return (
                jsonify({
                    "error": "Muitas solicitações para esta operação. Aguarde e tente novamente.",
                    "code": "RATE_LIMITED",
                }),
                429,
                {"Retry-After": str(window_seconds)},
            )
        connection.execute(
            "INSERT INTO api_rate_events(user_id,endpoint,ip_address) VALUES (?,?,?)",
            (int(_current_user()["id"]), endpoint, _client_ip()),
        )
        connection.commit()
    except Exception as error:
        connection.rollback()
        if _is_missing_table_error(error):
            # The limiter protects costly operations; it is not an access
            # rule. A missing table means the migration was not applied, so
            # log loudly and let authenticated, authorized requests proceed.
            app.logger.error(
                "Rate limit disabled: table api_rate_events is missing. "
                "Apply sql/security_rate_limits.sql to the database."
            )
            return None
        raise
    finally:
        connection.close()
    return None


def _is_missing_table_error(error: BaseException) -> bool:
    text = str(error).lower()
    return "no such table" in text or ("relation" in text and "does not exist" in text)


@app.before_request
def enforce_security():
    if not request.path.startswith("/api/"):
        return None
    if request.endpoint in PUBLIC_ENDPOINTS:
        return None
    if app.testing and app.config.get("AUTH_DISABLED"):
        g.current_user = {
            "id": 0, "email": "test@sisdev.local", "display_name": "Teste",
            "profile": "ADMINISTRADOR", "active": True,
            "permissions": ["*"], "modules": ["*"], "scopes": [],
        }
        return None
    token = str(session.get("auth_token") or "")
    user_agent = request.headers.get("User-Agent", "")
    mutating = request.method not in {"GET", "HEAD", "OPTIONS"}
    user = validate_session(token, user_agent=user_agent, touch=not mutating)
    if not user:
        session.clear()
        return jsonify({"error": "Autenticação necessária.", "code": "AUTH_REQUIRED"}), 401
    g.current_user = user
    if mutating:
        csrf = request.headers.get("X-CSRF-Token", "")
        if not csrf:
            return jsonify({"error": "Sessão inválida ou expirada.", "code": "CSRF_INVALID"}), 403
        confirmed_user = validate_session(token, csrf, user_agent=user_agent)
        if not confirmed_user:
            return jsonify({"error": "Sessão inválida ou expirada.", "code": "CSRF_INVALID"}), 403
        g.current_user = confirmed_user
    permission = ENDPOINT_PERMISSIONS.get(request.endpoint or "", "view")
    if not has_permission(user, permission):
        return jsonify({"error": "Você não possui permissão para esta operação.", "code": "FORBIDDEN"}), 403
    limited = _enforce_api_rate_limit(request.endpoint or "")
    if limited is not None:
        return limited
    return None


@app.after_request
def apply_security_headers(response: Any):
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; style-src 'self'; "
        "script-src 'self'; connect-src 'self'; object-src 'none'; "
        "base-uri 'self'; frame-ancestors 'none'; form-action 'self'",
    )
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    return response


def _json_value(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _row_dict(row: Any) -> dict[str, Any]:
    return {key: _json_value(value) for key, value in dict(row).items()}


def _safe_error(error: BaseException) -> str:
    text = str(error).strip()
    lowered = text.lower()
    if any(marker in lowered for marker in ("project size limit", "diskfull", "disk full", "could not extend file")):
        return "O banco Neon atingiu o limite de armazenamento. Libere espaço ou amplie o plano para continuar."
    if "workflow" in lowered or "queue" in lowered:
        return "Não foi possível iniciar a fila agora. Tente novamente em instantes."
    if "blob" in lowered:
        return "Não foi possível acessar o armazenamento de arquivos."
    if _is_missing_table_error(error):
        return (
            "A estrutura do banco está desatualizada: há uma migração pendente na pasta sql/. "
            "Avise o administrador do sistema."
        )
    if "database" in lowered or "postgres" in lowered or "psycopg" in lowered:
        return "Não foi possível acessar o banco Neon."
    if isinstance(error, ValueError) and any(text.startswith(prefix) for prefix in (
        "Fonte ", "Formato inválido", "Este envio", "A importação",
        "Todos os jobs", "Tabela de retenção inválida",
    )):
        return text[:500]
    return "O servidor encontrou um erro ao concluir a operação. Tente novamente."


def _job_payload(row: Any, *, include_error: bool = True) -> dict[str, Any]:
    result = _row_dict(row)
    # Storage identifiers and private download URLs never belong in the browser.
    result.pop("blob_path", None)
    result.pop("blob_url", None)
    result.pop("created_by", None)
    result.pop("scope_centers_json", None)
    result.pop("scope_properties_json", None)
    processed = int(result.get("processed_rows") or 0)
    total = int(result.get("total_rows") or 0)
    status = str(result.get("status") or "QUEUED")
    if total > 0:
        progress = min(100.0, round(processed * 100.0 / total, 1))
    else:
        progress = 100.0 if status in FINISHED_JOB_STATUSES else 0.0
    result["progress_percent"] = progress
    result["status_label"] = STATUS_LABELS.get(status, status.title())
    result["can_retry"] = status == "FAILED"
    if not include_error:
        result.pop("error_message", None)
    return result


def _timestamp_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _import_health_action(status: str, *, has_workflow: bool = False) -> str:
    if status == "MISSING":
        return "Enviar o arquivo desta fonte."
    if status == "FAILED":
        return "Corrigir a causa indicada e retomar do último lote confirmado."
    if status == "PROCESSING":
        return "Acompanhar o processamento; o progresso é salvo automaticamente."
    if status in {"STARTING", "QUEUED"}:
        return "Aguardar o worker." if has_workflow else "Iniciar o processamento desta fonte."
    if status == "COMPLETED_WITH_WARNINGS":
        return "Revisar os alertas antes de executar a conciliação."
    if status == "COMPLETED":
        return "Fonte pronta para conciliação."
    return "Verificar o estado desta fonte."


def _batch_payload(row: Any) -> dict[str, Any]:
    result = _row_dict(row)
    result.pop("created_by", None)
    result.pop("scope_centers_json", None)
    result.pop("scope_properties_json", None)
    result["required_sources"] = [
        item for item in str(result.get("required_sources") or "").split(",") if item
    ]
    return result


def _load_job(job_id: int) -> Any:
    connection = connect()
    try:
        owner_sql, owner_params = _owner_condition()
        return connection.execute(
            "SELECT * FROM import_jobs WHERE id=?" + owner_sql,
            [job_id, *owner_params],
        ).fetchone()
    finally:
        connection.close()


def _get_or_create_batch(connection: Any, user: dict[str, Any]) -> Any:
    created_by, scope_centers_json, scope_properties_json = _scope_snapshot(user)
    batch = connection.execute(
        """SELECT * FROM import_batches
           WHERE status IN ('OPEN','IMPORTING') AND created_by=?
           ORDER BY id DESC LIMIT 1""",
        (created_by,),
    ).fetchone()
    if batch is not None:
        return batch

    summary = json.dumps(
        {"sources": {}, "source_details": {}, "warnings": []}, ensure_ascii=False
    )
    run_id = connection.execute(
        "INSERT INTO import_runs(status,summary_json) VALUES ('RUNNING',?) RETURNING id",
        (summary,),
    ).fetchone()[0]
    required = ",".join(REQUIRED_IMPORT_SOURCES)
    return connection.execute(
        """INSERT INTO import_batches(
               run_id,created_by,scope_centers_json,scope_properties_json,status,required_sources
           ) VALUES (?,?,?,?, 'OPEN',?) RETURNING *""",
        (run_id, created_by, scope_centers_json, scope_properties_json, required),
    ).fetchone()


def _latest_jobs_for_batch(connection: Any, batch_id: int) -> dict[str, Any]:
    latest: dict[str, Any] = {}
    for row in connection.execute(
        "SELECT * FROM import_jobs WHERE batch_id=? ORDER BY id DESC", (batch_id,)
    ):
        latest.setdefault(str(row["source"]), row)
    return latest


def _batch_readiness(connection: Any, batch: Any) -> dict[str, Any]:
    required = [item for item in str(batch["required_sources"] or "").split(",") if item]
    latest = _latest_jobs_for_batch(connection, int(batch["id"]))
    missing = [source for source in required if source not in latest]
    unfinished = [
        source
        for source in required
        if source in latest and latest[source]["status"] not in FINISHED_JOB_STATUSES
    ]
    return {
        "ready": not missing and not unfinished,
        "missing_sources": missing,
        "unfinished_sources": unfinished,
        "jobs": {source: _job_payload(row) for source, row in latest.items()},
    }


def _run_coroutine(coroutine: Any) -> Any:
    """Run a short SDK call from Flask's synchronous WSGI handler."""

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coroutine)
    # This path mainly supports async test harnesses without nesting event loops.
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(asyncio.run, coroutine).result()


def _start_import_workflow(job_id: int) -> str:
    from workflow.imports import start_import

    run = _run_coroutine(start_import(job_id))
    return str(run.run_id)


def _start_reconciliation_workflow(batch_id: int) -> str:
    from workflow.imports import start_reconciliation

    run = _run_coroutine(start_reconciliation(batch_id))
    return str(run.run_id)


def _start_retention_workflow(run_id: int) -> str:
    from workflow.imports import start_retention

    run = _run_coroutine(start_retention(run_id))
    return str(run.run_id)


def _queue_job(job_id: int, *, manual_retry: bool = False, restart: bool = False):
    connection = connect()
    try:
        owner_sql, owner_params = _owner_condition()
        job = connection.execute(
            "SELECT * FROM import_jobs WHERE id=?" + owner_sql,
            [job_id, *owner_params],
        ).fetchone()
        if job is None:
            return jsonify({"error": "Importação não encontrada."}), 404
        if job["status"] == "SUPERSEDED":
            return jsonify({"error": "Este arquivo foi substituído por um envio mais recente."}), 409
        if job["status"] in FINISHED_JOB_STATUSES and not restart:
            return jsonify(_job_payload(job)), 200
        if job["status"] == "STARTING":
            return jsonify(_job_payload(job)), 202
        if (
            job["status"] in {"QUEUED", "PROCESSING"}
            and job.get("workflow_run_id")
            and not manual_retry
            and not restart
        ):
            return jsonify(_job_payload(job)), 202

        attempts = int(job.get("attempt_count") or 0)
        maximum = int(job.get("max_attempts") or 3)
        if attempts >= maximum and not manual_retry:
            return jsonify({
                "error": "O limite automático de tentativas foi atingido.",
                "retry_url": f"/api/import/{job_id}/retry",
            }), 409
        if manual_retry and attempts >= maximum:
            maximum = attempts + 1

        reset_sql = ""
        if restart:
            reset_sql = ",cursor_row=0,processed_rows=0,inserted_rows=0,duplicate_rows=0,error_rows=0,total_rows=0"
        claimed = connection.execute(
            f"""UPDATE import_jobs SET status='STARTING',workflow_run_id=NULL,
                attempt_count=attempt_count+1,max_attempts=?,error_message=NULL,
                finished_at=NULL,updated_at=CURRENT_TIMESTAMP{reset_sql}
                WHERE id=? AND status=?""",
            (maximum, job_id, job["status"]),
        )
        # Compare-and-set prevents two clicks from starting two workflow runs.
        if claimed.rowcount != 1:
            connection.rollback()
            current = connection.execute("SELECT * FROM import_jobs WHERE id=?", (job_id,)).fetchone()
            return jsonify(_job_payload(current)), 202
        connection.execute(
            """INSERT INTO import_job_events(job_id,status,cursor_row,processed_rows,total_rows,message)
               SELECT id,'STARTING',cursor_row,processed_rows,total_rows,? FROM import_jobs WHERE id=?""",
            ("Reprocessamento solicitado." if manual_retry else "Processamento solicitado.", job_id),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    try:
        workflow_run_id = _start_import_workflow(job_id)
    except Exception as error:
        message = _safe_error(error)
        connection = connect()
        try:
            connection.execute(
                """UPDATE import_jobs SET status='FAILED',error_message=?,finished_at=CURRENT_TIMESTAMP,
                   updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='STARTING'""",
                (message, job_id),
            )
            connection.commit()
        finally:
            connection.close()
        app.logger.exception("Could not start import workflow for job %s", job_id)
        return jsonify({"error": message, "job_id": job_id}), 503

    connection = connect()
    try:
        connection.execute(
            """UPDATE import_jobs SET workflow_run_id=?,
               status=CASE WHEN status='STARTING' THEN 'QUEUED' ELSE status END,
               updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            (workflow_run_id, job_id),
        )
        connection.commit()
        job = connection.execute("SELECT * FROM import_jobs WHERE id=?", (job_id,)).fetchone()
    finally:
        connection.close()
    payload = _job_payload(job)
    payload.update({"ok": True, "workflow_run_id": workflow_run_id})
    return jsonify(payload), 202


@app.errorhandler(RequestEntityTooLarge)
def request_too_large(_error: RequestEntityTooLarge):
    return jsonify({"error": "Arquivo maior que o limite atual de 4 MB."}), 413


@app.errorhandler(HTTPException)
def http_error(error: HTTPException):
    if request.path.startswith("/api/"):
        return jsonify({"error": error.description}), error.code
    return error


@app.errorhandler(UserInputError)
def user_input_error(error: UserInputError):
    # Mensagens de validação escritas para o usuário: devolvidas como estão.
    if request.path.startswith("/api/"):
        return jsonify({"error": str(error), "code": "INVALID_INPUT"}), error.status
    raise error


@app.errorhandler(Exception)
def unexpected_error(error: Exception):
    if request.path.startswith("/api/"):
        app.logger.exception("Unhandled API error")
        return jsonify({"error": _safe_error(error)}), 500
    raise error


@app.post("/api/auth/login")
def auth_login():
    ensure_bootstrap_admin()
    data = request.get_json(silent=True) or {}
    user, message = authenticate(
        str(data.get("email") or ""), str(data.get("password") or ""), _client_ip()
    )
    if not user:
        record_audit(
            user=None, action="LOGIN", module="AUTH", result="FAILED",
            new_value={"email": str(data.get("email") or "").strip().casefold()},
            ip_address=_client_ip(),
        )
        connection = connect()
        try:
            configured = int(connection.execute("SELECT COUNT(*) n FROM app_users").fetchone()["n"] or 0)
        finally:
            connection.close()
        code = "SETUP_REQUIRED" if not configured else "INVALID_CREDENTIALS"
        if configured and message.startswith("Muitas tentativas"):
            return jsonify({"error": message, "code": "RATE_LIMITED"}), 429, {"Retry-After": "900"}
        return jsonify({"error": message if configured else "Administrador inicial ainda não configurado.", "code": code}), 401 if configured else 503
    token, csrf = create_session(
        int(user["id"]), _client_ip(), request.headers.get("User-Agent", "")
    )
    session.clear()
    session.permanent = True
    session["auth_token"] = token
    session["csrf_token_public"] = csrf
    g.current_user = user
    _audit("LOGIN", "AUTH", entity_type="USER", entity_id=user["id"])
    return jsonify({"ok": True, "user": user, "csrf_token": csrf})


@app.get("/api/auth/me")
def auth_me():
    return jsonify({
        "authenticated": True,
        "user": _current_user(),
        "csrf_token": session.get("csrf_token_public") or "",
    })


@app.post("/api/auth/logout")
def auth_logout():
    token = str(session.get("auth_token") or "")
    _audit("LOGOUT", "AUTH", entity_type="USER", entity_id=_current_user().get("id"))
    revoke_session(token)
    session.clear()
    return jsonify({"ok": True})


@app.get("/api/auth/users")
def list_users():
    connection = connect()
    try:
        rows = connection.execute(
            "SELECT * FROM app_users WHERE deleted_at IS NULL ORDER BY display_name,email"
        ).fetchall()
        users = [public_user(row, connection=connection) for row in rows]
    finally:
        connection.close()
    return jsonify({"rows": users, "count": len(users), "profiles": list(PROFILES)})


@app.post("/api/auth/users")
def create_app_user():
    data = request.get_json(silent=True) or {}
    raw_scopes = data.get("scopes", []) or []
    if not isinstance(raw_scopes, list):
        return jsonify({"error": "Escopos devem ser enviados como uma lista."}), 400
    scopes = [
        (str(item.get("scope_type") or ""), str(item.get("scope_value") or ""))
        for item in raw_scopes[:200] if isinstance(item, dict)
    ]
    user = create_user(
        str(data.get("email") or ""), str(data.get("display_name") or ""),
        str(data.get("password") or ""), str(data.get("profile") or ""),
        scopes=scopes, active=bool(data.get("active", True)),
    )
    _audit("CREATE", "USERS", entity_type="USER", entity_id=user["id"], new_value=user)
    return jsonify({"ok": True, "user": user}), 201


@app.patch("/api/auth/users/<int:user_id>")
def update_app_user(user_id: int):
    data = request.get_json(silent=True) or {}
    if "scopes" in data and not isinstance(data.get("scopes"), list):
        return jsonify({"error": "Escopos devem ser enviados como uma lista."}), 400
    connection = connect()
    try:
        row = connection.execute(
            "SELECT * FROM app_users WHERE id=? AND deleted_at IS NULL", (user_id,)
        ).fetchone()
        if row is None:
            return jsonify({"error": "Usuário não encontrado."}), 404
        old_value = public_user(row, connection=connection)
        profile = str(data.get("profile", row["profile"])).strip().upper()
        if profile not in PROFILES:
            return jsonify({"error": "Perfil inválido."}), 400
        active = int(bool(data.get("active", bool(row["active"]))))
        if user_id == _current_user().get("id") and not active:
            return jsonify({"error": "Não é possível desativar o próprio usuário."}), 409
        if row["profile"] == "ADMINISTRADOR" and row["active"] and (profile != "ADMINISTRADOR" or not active):
            remaining_admins = connection.execute(
                """SELECT COUNT(*) n FROM app_users
                   WHERE id<>? AND profile='ADMINISTRADOR' AND active=1 AND deleted_at IS NULL""",
                (user_id,),
            ).fetchone()["n"]
            if not remaining_admins:
                return jsonify({"error": "É necessário manter ao menos um administrador ativo."}), 409
        email = normalize_email(data.get("email", row["email"]))
        if not email or len(email) > 254 or any(character.isspace() for character in email):
            return jsonify({"error": "Informe um usuário ou e-mail válido."}), 400
        duplicate = connection.execute(
            "SELECT id FROM app_users WHERE email=? AND id<>?", (email, user_id)
        ).fetchone()
        if duplicate:
            return jsonify({"error": "Já existe um usuário com esse identificador."}), 409
        display_name = str(data.get("display_name", row["display_name"])).strip()
        if not display_name:
            return jsonify({"error": "Informe o nome do usuário."}), 400
        if len(display_name) > 200:
            return jsonify({"error": "O nome do usuário excede o limite permitido."}), 400
        password = str(data.get("password") or "")
        password_hash = hash_password(password) if password else row["password_hash"]
        connection.execute(
            """UPDATE app_users SET email=?,display_name=?,profile=?,active=?,password_hash=?,updated_at=CURRENT_TIMESTAMP
               WHERE id=?""",
            (email, display_name, profile, active, password_hash, user_id),
        )
        if password or not active:
            connection.execute(
                "UPDATE auth_sessions SET revoked_at=CURRENT_TIMESTAMP WHERE user_id=? AND revoked_at IS NULL",
                (user_id,),
            )
        if "scopes" in data:
            connection.execute("DELETE FROM user_scopes WHERE user_id=?", (user_id,))
            for item in (data.get("scopes") or [])[:200]:
                if not isinstance(item, dict):
                    continue
                scope_type = str(item.get("scope_type") or "").strip().upper()
                scope_value = str(item.get("scope_value") or "").strip()
                if scope_type in {"CENTER", "UNIT", "PROPERTY"} and scope_value and len(scope_value) <= 200:
                    connection.execute(
                        "INSERT INTO user_scopes(user_id,scope_type,scope_value) VALUES (?,?,?) ON CONFLICT(user_id,scope_type,scope_value) DO NOTHING",
                        (user_id, scope_type, scope_value),
                    )
        connection.commit()
        updated = connection.execute("SELECT * FROM app_users WHERE id=?", (user_id,)).fetchone()
        new_value = public_user(updated, connection=connection)
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    _audit(
        "UPDATE", "USERS", entity_type="USER", entity_id=user_id,
        old_value=old_value, new_value=new_value,
        justification=str(data.get("justification") or ""),
    )
    return jsonify({"ok": True, "user": new_value})


@app.delete("/api/auth/users/<int:user_id>")
def delete_app_user(user_id: int):
    if user_id == _current_user().get("id"):
        return jsonify({"error": "Não é possível excluir o próprio usuário."}), 409
    data = request.get_json(silent=True) or {}
    connection = connect()
    try:
        row = connection.execute(
            "SELECT * FROM app_users WHERE id=? AND deleted_at IS NULL", (user_id,)
        ).fetchone()
        if row is None:
            return jsonify({"error": "Usuário não encontrado."}), 404
        old_value = public_user(row, connection=connection)
        if row["profile"] == "ADMINISTRADOR" and row["active"]:
            remaining_admins = connection.execute(
                """SELECT COUNT(*) n FROM app_users
                   WHERE id<>? AND profile='ADMINISTRADOR' AND active=1 AND deleted_at IS NULL""",
                (user_id,),
            ).fetchone()["n"]
            if not remaining_admins:
                return jsonify({"error": "É necessário manter ao menos um administrador ativo."}), 409
        deleted_identity = (
            f"deleted-{user_id}-{hashlib.sha256(str(row['email']).encode('utf-8')).hexdigest()[:12]}"
        )
        connection.execute(
            """UPDATE app_users SET email=?,display_name=?,active=0,password_hash=?,
               deleted_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            (
                deleted_identity,
                f"Usuário excluído #{user_id}",
                hash_password(os.urandom(32).hex()),
                user_id,
            ),
        )
        connection.execute("DELETE FROM user_scopes WHERE user_id=?", (user_id,))
        connection.execute(
            "UPDATE auth_sessions SET revoked_at=CURRENT_TIMESTAMP WHERE user_id=? AND revoked_at IS NULL",
            (user_id,),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    _audit(
        "DELETE", "USERS", entity_type="USER", entity_id=user_id,
        old_value=old_value, new_value={"deleted": True},
        justification=str(data.get("justification") or "Exclusão solicitada pelo administrador."),
    )
    return jsonify({"ok": True, "deleted_user_id": user_id})


@app.post("/api/admin/backups")
def create_backup():
    content = _configuration_snapshot()
    checksum = hashlib.sha256(content).hexdigest()
    name = f"config-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.json"
    storage_path = _store_private_backup(content, name)
    connection = connect()
    try:
        row = connection.execute(
            """INSERT INTO backup_registry(requested_by,provider,storage_path,checksum,status,details_json)
               VALUES (?,?,?,?, 'CREATED', ?) RETURNING *""",
            (
                _current_user().get("id"), "VERCEL_BLOB" if not storage_path.startswith("local:") else "LOCAL_PRIVATE",
                storage_path, checksum,
                json.dumps({"kind": "configuration", "restore_tested": False}, ensure_ascii=False),
            ),
        ).fetchone()
        connection.commit()
    finally:
        connection.close()
    _audit("CREATE_BACKUP", "BACKUP", entity_type="BACKUP", entity_id=row["id"], new_value={"checksum": checksum})
    return jsonify({"ok": True, "backup": {"id": row["id"], "status": row["status"], "checksum": checksum}}), 201


@app.post("/api/admin/backups/<int:backup_id>/restore-test")
def test_restore_backup(backup_id: int):
    connection = connect()
    try:
        row = connection.execute("SELECT * FROM backup_registry WHERE id=?", (backup_id,)).fetchone()
    finally:
        connection.close()
    if row is None:
        return jsonify({"error": "Backup não encontrado."}), 404
    content = _read_private_backup(row["storage_path"])
    valid_checksum = hmac.compare_digest(hashlib.sha256(content).hexdigest(), row["checksum"])
    try:
        payload = json.loads(content)
        valid_structure = payload.get("version") == 1 and isinstance(payload.get("app_settings"), list) and isinstance(payload.get("reconciliation_mappings"), list)
    except (UnicodeDecodeError, json.JSONDecodeError):
        valid_structure = False
    result = "VERIFIED" if valid_checksum and valid_structure else "FAILED"
    connection = connect()
    try:
        connection.execute(
            "UPDATE backup_registry SET restore_result=? WHERE id=?", (result, backup_id)
        )
        connection.commit()
    finally:
        connection.close()
    _audit("TEST_RESTORE", "BACKUP", result=result, entity_type="BACKUP", entity_id=backup_id)
    return jsonify({"ok": result == "VERIFIED", "result": result}), 200 if result == "VERIFIED" else 422


@app.post("/api/admin/backups/<int:backup_id>/restore")
def restore_backup(backup_id: int):
    data = request.get_json(silent=True) or {}
    if data.get("confirm") is not True or not str(data.get("justification") or "").strip():
        return jsonify({"error": "Confirmação e justificativa são obrigatórias para restaurar."}), 400
    connection = connect()
    try:
        row = connection.execute("SELECT * FROM backup_registry WHERE id=?", (backup_id,)).fetchone()
    finally:
        connection.close()
    if row is None:
        return jsonify({"error": "Backup não encontrado."}), 404
    content = _read_private_backup(row["storage_path"])
    if not hmac.compare_digest(hashlib.sha256(content).hexdigest(), row["checksum"]):
        return jsonify({"error": "O backup não passou na verificação de integridade."}), 422
    payload = json.loads(content)
    connection = connect()
    try:
        for setting in payload.get("app_settings", []):
            connection.execute(
                """INSERT INTO app_settings(key,value,updated_at) VALUES (?,?,CURRENT_TIMESTAMP)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP""",
                (setting["key"], setting["value"]),
            )
        for mapping in payload.get("reconciliation_mappings", []):
            connection.execute(
                """INSERT INTO reconciliation_mappings(mapping_type,source_value,target_value,metadata_json,status)
                   VALUES (?,?,?,?,?) ON CONFLICT(mapping_type,source_value) DO UPDATE SET
                   target_value=excluded.target_value,metadata_json=excluded.metadata_json,
                   status=excluded.status,updated_at=CURRENT_TIMESTAMP""",
                (mapping["mapping_type"], mapping["source_value"], mapping["target_value"], mapping.get("metadata_json"), mapping.get("status", "ACTIVE")),
            )
        connection.execute(
            "UPDATE backup_registry SET restored_at=CURRENT_TIMESTAMP,restore_result='RESTORED' WHERE id=?",
            (backup_id,),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    _audit(
        "RESTORE", "BACKUP", entity_type="BACKUP", entity_id=backup_id,
        justification=str(data.get("justification") or ""),
    )
    return jsonify({"ok": True, "result": "RESTORED"})


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "queue": "vercel-workflow", "database": "neon-or-sqlite"})


@app.get("/api/admin/storage")
def storage_overview():
    connection = connect()
    try:
        return jsonify(_storage_snapshot(connection))
    finally:
        connection.close()


@app.put("/api/admin/storage/policy")
def update_storage_policy():
    data = request.get_json(silent=True) or {}
    try:
        keep_recent = int(data.get("keep_recent_runs"))
    except (TypeError, ValueError):
        return jsonify({"error": "Informe uma quantidade válida de ciclos."}), 400
    if not 1 <= keep_recent <= 20:
        return jsonify({"error": "A retenção deve ficar entre 1 e 20 ciclos."}), 400
    connection = connect()
    try:
        previous = _storage_keep_recent_runs(connection)
        connection.execute(
            """INSERT INTO app_settings(key,value,updated_at)
               VALUES ('storage_keep_recent_runs',?,CURRENT_TIMESTAMP)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP""",
            (str(keep_recent),),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    _audit(
        "UPDATE_RETENTION_POLICY", "STORAGE", entity_type="SETTING",
        entity_id="storage_keep_recent_runs", old_value=previous,
        new_value=keep_recent,
    )
    return jsonify({"ok": True, "keep_recent_runs": keep_recent})


@app.post("/api/admin/storage/archive/<int:run_id>")
def archive_import_run(run_id: int):
    data = request.get_json(silent=True) or {}
    if str(data.get("confirmation") or "").strip() != f"ARQUIVAR {run_id}":
        return jsonify({"error": f"Confirme a operação informando ARQUIVAR {run_id}."}), 400

    connection = connect()
    try:
        run = connection.execute("SELECT * FROM import_runs WHERE id=?", (run_id,)).fetchone()
        if run is None:
            return jsonify({"error": "Ciclo não encontrado."}), 404
        existing = connection.execute(
            "SELECT * FROM run_archives WHERE run_id=?", (run_id,)
        ).fetchone()
        if existing is not None:
            if existing["status"] in {"QUEUED", "PROCESSING"}:
                return jsonify({
                    "ok": True, "archive": _row_dict(existing),
                    "message": "O arquivamento deste ciclo já está em andamento.",
                }), 202
            return jsonify({"error": "Este ciclo já possui uma tentativa de arquivamento."}), 409
        if run["status"] != "SUCCESS":
            return jsonify({"error": "Somente ciclos concluídos podem ser arquivados."}), 409
        keep_recent = _storage_keep_recent_runs(connection)
        protected = connection.execute(
            "SELECT id FROM import_runs WHERE status<>'ARCHIVED' ORDER BY id DESC LIMIT ?",
            (keep_recent,),
        ).fetchall()
        if run_id in {int(row["id"]) for row in protected}:
            return jsonify({
                "error": f"Este ciclo está protegido pela política dos {keep_recent} mais recentes."
            }), 409
        jobs = connection.execute(
            """SELECT id,source,source_file,blob_path,file_sha256,file_size,status,
                      processed_rows,inserted_rows,duplicate_rows,error_rows,total_rows,
                      created_at,finished_at
               FROM import_jobs WHERE run_id=? ORDER BY id""",
            (run_id,),
        ).fetchall()
        originals = [row for row in jobs if str(row.get("blob_path") or "").strip()]
        if not originals:
            return jsonify({
                "error": "O ciclo não possui arquivos originais privados; arquivamento bloqueado."
            }), 409
        per_run, _totals = _run_row_counts(connection)
        counts = per_run.get(run_id, {})
    finally:
        connection.close()

    manifest = {
        "version": 1,
        "run_id": run_id,
        "archived_at": datetime.now(timezone.utc).isoformat(),
        "run": _row_dict(run),
        "row_counts": counts,
        "original_files": [_row_dict(row) for row in originals],
        "restore_instruction": "Recriar um ciclo e reprocessar os arquivos privados relacionados.",
    }
    manifest_content = json.dumps(
        manifest, ensure_ascii=False, default=str, separators=(",", ":")
    ).encode("utf-8")
    manifest_checksum = hashlib.sha256(manifest_content).hexdigest()
    manifest_path = _store_private_backup(
        manifest_content,
        f"archives/run-{run_id}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json",
    )

    connection = connect()
    try:
        archive = connection.execute(
            """INSERT INTO run_archives(
                   run_id,requested_by,manifest_path,manifest_checksum,status,
                   retained_originals,released_rows,details_json
               ) VALUES (?,?,?,?, 'QUEUED',?,0,?) RETURNING *""",
            (
                run_id, int(_current_user()["id"]), manifest_path, manifest_checksum,
                len(originals),
                json.dumps({"row_counts": counts}, ensure_ascii=False),
            ),
        ).fetchone()
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    try:
        workflow_run_id = _start_retention_workflow(run_id)
    except Exception as error:
        message = _safe_error(error)
        connection = connect()
        try:
            connection.execute(
                "UPDATE run_archives SET status='FAILED',details_json=? WHERE run_id=?",
                (json.dumps({"error": message}, ensure_ascii=False), run_id),
            )
            connection.commit()
        finally:
            connection.close()
        return jsonify({"error": message, "run_id": run_id}), 503

    connection = connect()
    try:
        connection.execute(
            "UPDATE run_archives SET workflow_run_id=? WHERE run_id=?",
            (workflow_run_id, run_id),
        )
        connection.commit()
        archive = connection.execute(
            "SELECT * FROM run_archives WHERE run_id=?", (run_id,)
        ).fetchone()
    finally:
        connection.close()

    _audit(
        "QUEUE_IMPORT_RUN_ARCHIVE", "STORAGE", entity_type="IMPORT_RUN", entity_id=run_id,
        new_value={
            "retained_originals": len(originals), "manifest_checksum": manifest_checksum,
            "workflow_run_id": workflow_run_id,
        },
        justification=str(data.get("justification") or "Retenção administrativa de armazenamento."),
        critical=False,
    )
    return jsonify({
        "ok": True,
        "archive": {
            "id": archive["id"], "run_id": run_id, "status": archive["status"],
            "retained_originals": len(originals), "released_rows": 0,
            "workflow_run_id": workflow_run_id,
        },
    }), 202


@app.get("/api/dashboard")
def dashboard():
    try:
        filters = _scoped_filters(request.args.to_dict())
    except PermissionError as error:
        return jsonify({"error": str(error), "code": "SCOPE_FORBIDDEN"}), 403
    return jsonify(dashboard_v2(filters))


@app.get("/api/page/<page>")
def page(page: str):
    if page not in set(_current_user().get("modules") or []) and "*" not in set(_current_user().get("modules") or []):
        return jsonify({"error": "Módulo não autorizado para este perfil."}), 403
    if page == "logs" and not has_permission(_current_user(), "view_audit"):
        return jsonify({"error": "Trilha de auditoria não autorizada."}), 403
    if page == "users":
        if not has_permission(_current_user(), "manage_users"):
            return jsonify({"error": "Administração de usuários não autorizada."}), 403
        try:
            page_number = max(1, int(request.args.get("page", 1)))
        except (TypeError, ValueError):
            page_number = 1
        try:
            per_page = int(request.args.get("per_page", 50))
        except (TypeError, ValueError):
            per_page = 50
        if per_page not in {25, 50, 100, 250}:
            per_page = 50
        sort_column = {
            "display_name": "display_name", "email": "email", "profile": "profile",
            "active": "active", "created_at": "created_at",
        }.get(str(request.args.get("sort") or ""), "display_name")
        sort_direction = "DESC" if str(request.args.get("order") or "").lower() == "desc" else "ASC"
        connection = connect()
        try:
            total = int(connection.execute(
                "SELECT COUNT(*) n FROM app_users WHERE deleted_at IS NULL"
            ).fetchone()["n"] or 0)
            total_pages = (total + per_page - 1) // per_page if total else 0
            if total_pages and page_number > total_pages:
                page_number = total_pages
            offset = (page_number - 1) * per_page
            users = [public_user(row, connection=connection) for row in connection.execute(
                f"""SELECT * FROM app_users WHERE deleted_at IS NULL
                    ORDER BY {sort_column} {sort_direction},id LIMIT ? OFFSET ?""",
                (per_page, offset),
            )]
        finally:
            connection.close()
        return jsonify({
            "page": "users", "rows": users, "summary": None,
            "pagination": {
                "page": page_number, "per_page": per_page, "total": total,
                "total_pages": total_pages,
                "from": offset + 1 if users else 0, "to": offset + len(users),
            },
        })
    try:
        filters = _scoped_filters(request.args.to_dict())
    except PermissionError as error:
        return jsonify({"error": str(error), "code": "SCOPE_FORBIDDEN"}), 403
    return jsonify(page_records_v2(page, filters))


@app.get("/api/settings/rt-preference")
def get_rt_preference():
    return jsonify(rt_preference_options())


@app.get("/api/regularization/<document_id>")
def regularization_detail(document_id: str):
    try:
        filters = _scoped_filters(request.args.to_dict())
    except PermissionError as error:
        return jsonify({"error": str(error), "code": "SCOPE_FORBIDDEN"}), 403
    detail = regularization_document_detail(document_id, filters)
    if detail is None:
        return jsonify({"error": "Nota fiscal não encontrada na fila atual."}), 404
    document = detail.get("document") or {}
    _audit(
        "VIEW_DETAIL", "REGULARIZATION", entity_type="DOCUMENT", entity_id=document_id,
        new_value={"nf": document.get("numero_nfe"), "series": document.get("serie")},
        critical=False,
    )
    return jsonify(detail)


@app.post("/api/regularization/<document_id>/decisions")
def record_regularization_decision(document_id: str):
    data = request.get_json(silent=True) or {}
    decision_type = str(data.get("decision_type") or "").strip().upper()
    allowed = {
        "SELECT_RECIPE", "CONFIRM_RECIPE", "REJECT_RECIPE",
        "CONFIRM_MOVEMENT", "REJECT_MOVEMENT", "TREAT_PENDING",
    }
    if decision_type not in allowed:
        return jsonify({"error": "Tipo de decisão não suportado."}), 400
    selected_ids = data.get("selected_ids") or []
    if not isinstance(selected_ids, list):
        return jsonify({"error": "A seleção deve ser uma lista."}), 400
    selected_ids = list(dict.fromkeys(
        str(value).strip() for value in selected_ids if str(value).strip()
    ))[:200]
    movement_id = str(data.get("movement_id") or "").strip()
    if movement_id and movement_id not in selected_ids:
        selected_ids.append(movement_id)
    if decision_type == "CONFIRM_RECIPE" and not selected_ids:
        return jsonify({"error": "Selecione ao menos uma receita antes de confirmar."}), 400
    if decision_type in {"CONFIRM_MOVEMENT", "REJECT_MOVEMENT"} and not selected_ids:
        return jsonify({"error": "Selecione ao menos uma movimentação da saída original."}), 400
    try:
        detail_filters = _scoped_filters({})
    except PermissionError as error:
        return jsonify({"error": str(error), "code": "SCOPE_FORBIDDEN"}), 403
    detail = regularization_document_detail(document_id, detail_filters)
    if detail is None:
        return jsonify({"error": "Nota fiscal não encontrada na fila atual."}), 404
    recipe_ids = {str(item.get("recipe_id")) for item in detail.get("recipes", []) if item.get("recipe_id")}
    if decision_type in {"SELECT_RECIPE", "CONFIRM_RECIPE", "REJECT_RECIPE"}:
        unknown_ids = [value for value in selected_ids if value not in recipe_ids]
        if unknown_ids:
            return jsonify({"error": "Uma ou mais receitas não pertencem a esta nota fiscal."}), 400
    if decision_type == "CONFIRM_RECIPE":
        recipes = {str(item.get("recipe_id")): item for item in detail.get("recipes", [])}
        selected_total = sum(float(recipes[value].get("quantidade_receita") or 0) for value in selected_ids)
        required_total = float((detail.get("recipe_selection") or {}).get("required") or 0)
        tolerance = max(0.001, abs(required_total) * 0.000001)
        if abs(selected_total - required_total) > tolerance:
            return jsonify({
                "error": "O volume das receitas selecionadas não corresponde ao volume necessário.",
                "required": required_total,
                "selected": selected_total,
                "difference": round(required_total - selected_total, 6),
            }), 400
    if decision_type in {"CONFIRM_MOVEMENT", "REJECT_MOVEMENT"}:
        suggested_movements = {
            str(item.get("id")) for item in (detail.get("return_chain") or {}).get("movements", [])
            if item.get("id")
        }
        unknown_ids = [value for value in selected_ids if value not in suggested_movements]
        if not suggested_movements or unknown_ids:
            return jsonify({"error": "Uma ou mais movimentações não pertencem ao retorno desta nota fiscal."}), 400
    justification = str(data.get("justification") or "").strip()[:2000]
    status = "CONFIRMED" if decision_type.startswith("CONFIRM_") else "REJECTED" if decision_type.startswith("REJECT_") else "SAVED"
    connection = connect()
    try:
        row = connection.execute(
            """INSERT INTO document_decisions(
                   run_id,document_key,decision_type,selected_ids_json,status,justification,user_id
               ) VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(run_id,document_key,decision_type) DO UPDATE SET
                   selected_ids_json=excluded.selected_ids_json,status=excluded.status,
                   justification=excluded.justification,user_id=excluded.user_id,
                   updated_at=CURRENT_TIMESTAMP
               RETURNING *""",
            (
                detail["run_id"], document_id, decision_type,
                json.dumps(selected_ids, ensure_ascii=False), status, justification,
                int(_current_user()["id"]),
            ),
        ).fetchone()
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    document = detail.get("document") or {}
    _audit(
        decision_type, "REGULARIZATION", entity_type="DOCUMENT", entity_id=document_id,
        new_value={
            "nf": document.get("numero_nfe"), "selected_ids": selected_ids,
            "decision_status": status,
        },
        justification=justification,
    )
    payload = _row_dict(row)
    payload["selected_ids"] = selected_ids
    payload.pop("selected_ids_json", None)
    return jsonify({"ok": True, "decision": payload})


@app.post("/api/settings/rt-preference")
def post_rt_preference():
    value = str((request.get_json(silent=True) or {}).get("preferred_rt", "")).strip()
    if len(value) > 200:
        return jsonify({"error": "A preferência de RT excede o limite permitido."}), 400
    old = rt_preference_options().get("preferred_rt")
    set_preferred_rt(value)
    _audit("UPDATE", "SETTINGS", entity_type="SETTING", entity_id="preferred_rt", old_value=old, new_value=value)
    return jsonify({"ok": True, "preferred_rt": value})


@app.get("/api/mappings")
def list_mappings():
    mapping_type = request.args.get("type", "").strip()
    status = request.args.get("status", "ACTIVE").strip().upper()
    if mapping_type and mapping_type not in MAPPING_TYPES:
        return jsonify({"error": "Tipo de mapeamento inválido."}), 400
    clauses, params = [], []
    if mapping_type:
        clauses.append("mapping_type=?")
        params.append(mapping_type)
    if status:
        clauses.append("status=?")
        params.append(status)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    connection = connect()
    try:
        rows = connection.execute(
            "SELECT * FROM reconciliation_mappings" + where + " ORDER BY mapping_type,source_value",
            params,
        ).fetchall()
    finally:
        connection.close()
    if not _is_admin():
        actor = _current_user()
        allowed_properties = {key(value) for value in scope_values(actor, "PROPERTY")}
        allowed_centers = {
            text(value)
            for value in scope_values(actor, "CENTER") + scope_values(actor, "UNIT")
        }
        rows = [
            row for row in rows
            if row["mapping_type"] not in {"property_cnpj", "cnpj_center_ure"}
            or (
                row["mapping_type"] == "property_cnpj"
                and key(row["source_value"]) in allowed_properties
            )
            or (
                row["mapping_type"] == "cnpj_center_ure"
                and text(row["target_value"]) in allowed_centers
            )
        ]
    return jsonify({"rows": [_row_dict(row) for row in rows], "count": len(rows)})


@app.post("/api/pending/<int:reconciliation_id>/actions")
def record_pending_action(reconciliation_id: int):
    data = request.get_json(silent=True) or {}
    action = str(data.get("action") or "").strip().upper()
    reason = str(data.get("reason") or "").strip()[:2000]
    if action not in {"REGISTER_NOTE", "REQUEST_REVIEW", "CONFIRM_REGULARIZED"}:
        return jsonify({"error": "Ação de tratamento inválida."}), 400
    if not reason:
        return jsonify({"error": "Informe a justificativa do tratamento."}), 400
    connection = connect()
    try:
        scoped = _scoped_filters({})
        allowed_centers = scoped.get("allowed_centers")
        reconciliation = connection.execute(
            """SELECT r.id,r.status,r.diagnosis,e.center
               FROM reconciliations r
               JOIN expected_movements e ON e.id=r.expected_id
               WHERE r.id=?""",
            (reconciliation_id,),
        ).fetchone()
        if reconciliation is None:
            return jsonify({"error": "Pendência não encontrada."}), 404
        if allowed_centers is not None and str(reconciliation.get("center") or "") not in {
            str(value) for value in allowed_centers
        }:
            # Do not reveal whether an identifier exists outside the caller's scope.
            return jsonify({"error": "Pendência não encontrada."}), 404
        entry = connection.execute(
            """INSERT INTO action_history(reconciliation_id,action,user_name,reason)
               VALUES (?,?,?,?) RETURNING *""",
            (reconciliation_id, action, _current_user().get("email"), reason),
        ).fetchone()
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    _audit(
        "TREAT_PENDING", "PENDING", entity_type="RECONCILIATION", entity_id=reconciliation_id,
        old_value=_row_dict(reconciliation), new_value={"action": action, "reason": reason},
        justification=reason,
    )
    return jsonify({"ok": True, "action": _row_dict(entry)}), 201


@app.post("/api/mappings")
def save_mapping():
    data = request.get_json(silent=True) or {}
    mapping_type = str(data.get("mapping_type") or "").strip()
    source_value = str(data.get("source_value") or "").strip()
    target_value = str(data.get("target_value") or "").strip()
    can_manage = has_permission(_current_user(), "manage_mappings")
    can_suggest = has_permission(_current_user(), "suggest_mappings")
    if not can_manage and not can_suggest:
        return jsonify({"error": "Você não possui permissão para sugerir correspondências."}), 403
    status = str(data.get("status") or ("ACTIVE" if can_manage else "SUGGESTED")).strip().upper()
    if not can_manage:
        status = "SUGGESTED"
    metadata = data.get("metadata")
    if mapping_type not in MAPPING_TYPES:
        return jsonify({"error": "Tipo de mapeamento inválido."}), 400
    if not source_value or not target_value:
        return jsonify({"error": "Origem e destino são obrigatórios."}), 400
    if len(source_value) > 500 or len(target_value) > 500:
        return jsonify({"error": "Origem ou destino excede o limite permitido."}), 400
    if status not in {"ACTIVE", "INACTIVE", "SUGGESTED", "REJECTED"}:
        return jsonify({"error": "Status de mapeamento inválido."}), 400
    if metadata is not None and not isinstance(metadata, (dict, list)):
        return jsonify({"error": "metadata deve ser um objeto ou uma lista."}), 400
    metadata_json = json.dumps(metadata, ensure_ascii=False) if metadata is not None else None
    if metadata_json and len(metadata_json.encode("utf-8")) > 64 * 1024:
        return jsonify({"error": "Os metadados excedem o limite permitido."}), 400
    connection = connect()
    try:
        previous = connection.execute(
            "SELECT * FROM reconciliation_mappings WHERE mapping_type=? AND source_value=?",
            (mapping_type, source_value),
        ).fetchone()
        row = connection.execute(
            """INSERT INTO reconciliation_mappings(
                   mapping_type,source_value,target_value,metadata_json,status
               ) VALUES (?,?,?,?,?)
               ON CONFLICT(mapping_type,source_value) DO UPDATE SET
                 target_value=excluded.target_value,metadata_json=excluded.metadata_json,
                 status=excluded.status,updated_at=CURRENT_TIMESTAMP
               RETURNING *""",
            (mapping_type, source_value, target_value, metadata_json, status),
        ).fetchone()
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    audit_action = "APPROVE_MAPPING" if status == "ACTIVE" and previous and previous.get("status") == "SUGGESTED" else "SUGGEST_MAPPING" if status == "SUGGESTED" else "UPDATE" if previous else "CREATE"
    _audit(
        audit_action, "MAPPINGS", entity_type=mapping_type,
        entity_id=source_value, old_value=_row_dict(previous) if previous else None,
        new_value=_row_dict(row), justification=str(data.get("justification") or ""),
    )
    return jsonify({"ok": True, "mapping": _row_dict(row)})


@app.post("/api/upload")
def upload_data():
    source = request.form.get("source", "").strip()
    upload = request.files.get("file")
    if source not in ALLOWED_SOURCES or upload is None or not upload.filename:
        return jsonify({"error": "Fonte ou arquivo inválido."}), 400
    extension = Path(upload.filename).suffix.lower()
    accepted = {".pdf"} if source == "sisdev_stock" else {".xlsx", ".xls"}
    if extension not in accepted:
        expected = "PDF" if source == "sisdev_stock" else "XLSX ou XLS"
        return jsonify({"error": f"Formato inválido; envie {expected}."}), 400

    # Validate the real file signature and reject active workbook content. The
    # parser never executes macros, but rejecting them here narrows the attack
    # surface and gives the user an actionable message.
    header = upload.stream.read(8)
    upload.stream.seek(0)
    if extension == ".pdf" and not header.startswith(b"%PDF-"):
        return jsonify({"error": "O conteúdo enviado não é um PDF válido."}), 400
    if extension in {".xlsx", ".xls"}:
        spreadsheet_error = _spreadsheet_upload_error(upload.stream, extension)
        if spreadsheet_error:
            return jsonify({"error": spreadsheet_error}), 400
        if extension == ".xls" and header.startswith(b"PK"):
            app.logger.info(
                "Accepted OOXML workbook with legacy .xls filename",
                extra={"source": source, "upload_filename": secure_filename(upload.filename)},
            )

    file_content = upload.stream.read()
    upload.stream.seek(0)
    file_sha256 = hashlib.sha256(file_content).hexdigest()
    file_size = len(file_content)
    actor = _current_user()

    # Establish the cycle before sending bytes to Blob, then reuse an existing
    # job when the same source/file was already uploaded to this cycle.
    connection = connect()
    try:
        batch = _get_or_create_batch(connection, actor)
        duplicate = connection.execute(
            """SELECT * FROM import_jobs
               WHERE batch_id=? AND source=? AND file_sha256=?
                 AND status<>'SUPERSEDED'
               ORDER BY id DESC LIMIT 1""",
            (batch["id"], source, file_sha256),
        ).fetchone()
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    if duplicate is not None:
        payload = _job_payload(duplicate)
        payload.update({
            "ok": True,
            "job_id": duplicate["id"],
            "batch_id": duplicate["batch_id"],
            "run_id": duplicate["run_id"],
            "file": duplicate["source_file"],
            "duplicate_upload": True,
            "message": "Este arquivo já foi enviado para a fonte neste ciclo; o job existente foi reutilizado.",
        })
        _audit(
            "IMPORT_DUPLICATE_BLOCKED", "IMPORTS", entity_type="IMPORT_JOB",
            entity_id=duplicate["id"], new_value={"source": source, "file_sha256": file_sha256},
            critical=False,
        )
        return jsonify(payload), 200

    from vercel.blob import BlobClient

    pathname = f"sisdev/{source}/{secure_filename(upload.filename)}"
    with BlobClient() as client:
        blob = client.put(
            pathname,
            upload.stream,
            access="private",
            add_random_suffix=True,
            content_type=upload.mimetype or None,
        )

    connection = connect()
    try:
        created_by, scope_centers_json, scope_properties_json = _scope_snapshot(actor)
        connection.execute(
            """UPDATE import_jobs SET status='SUPERSEDED',finished_at=CURRENT_TIMESTAMP,
               updated_at=CURRENT_TIMESTAMP
               WHERE batch_id=? AND source=? AND status<>'SUPERSEDED'""",
            (batch["id"], source),
        )
        job = connection.execute(
            """INSERT INTO import_jobs(
                   batch_id,run_id,created_by,scope_centers_json,scope_properties_json,
                   source,source_file,blob_path,blob_url,file_sha256,file_size,status
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,'QUEUED') RETURNING *""",
            (
                batch["id"],
                batch["run_id"],
                created_by,
                scope_centers_json,
                scope_properties_json,
                source,
                secure_filename(upload.filename),
                blob.pathname,
                blob.download_url or blob.url,
                file_sha256,
                file_size,
            ),
        ).fetchone()
        connection.execute(
            """INSERT INTO import_job_events(job_id,status,message)
               VALUES (?,'QUEUED','Arquivo recebido e aguardando processamento.')""",
            (job["id"],),
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    payload = _job_payload(job)
    payload.update({
        "ok": True,
        "job_id": job["id"],
        "batch_id": batch["id"],
        "run_id": batch["run_id"],
        "file": upload.filename,
    })
    _audit(
        "IMPORT_UPLOAD", "IMPORTS", entity_type="IMPORT_JOB", entity_id=job["id"],
        new_value={
            "source": source, "file": secure_filename(upload.filename),
            "size": file_size, "file_sha256": file_sha256, "batch_id": batch["id"],
        },
    )
    return jsonify(payload), 201


@app.post("/api/import")
def legacy_import():
    return jsonify({
        "error": "O processamento global foi desativado para evitar timeout.",
        "next": "Envie cada fonte e use POST /api/import/<job_id>.",
    }), 410


@app.post("/api/import/<int:job_id>")
def start_import_job(job_id: int):
    data = request.get_json(silent=True) or {}
    response = _queue_job(job_id, restart=bool(data.get("restart")))
    _audit("IMPORT_PROCESS", "IMPORTS", entity_type="IMPORT_JOB", entity_id=job_id)
    return response


@app.get("/api/import/<int:job_id>")
def import_job_status(job_id: int):
    connection = connect()
    try:
        owner_sql, owner_params = _owner_condition()
        job = connection.execute(
            "SELECT * FROM import_jobs WHERE id=?" + owner_sql,
            [job_id, *owner_params],
        ).fetchone()
        if job is None:
            return jsonify({"error": "Importação não encontrada."}), 404
        events = connection.execute(
            """SELECT status,cursor_row,processed_rows,total_rows,message,created_at
               FROM import_job_events WHERE job_id=? ORDER BY id DESC LIMIT 20""",
            (job_id,),
        ).fetchall()
    finally:
        connection.close()
    payload = _job_payload(job)
    payload["events"] = [_row_dict(event) for event in events]
    return jsonify(payload)


@app.post("/api/import/<int:job_id>/retry")
def retry_import_job(job_id: int):
    data = request.get_json(silent=True) or {}
    response = _queue_job(job_id, manual_retry=True, restart=bool(data.get("restart")))
    _audit("IMPORT_RETRY", "IMPORTS", entity_type="IMPORT_JOB", entity_id=job_id)
    return response


@app.get("/api/import-jobs")
def list_import_jobs():
    clauses, params = [], []
    for argument, column in (("batch_id", "batch_id"), ("source", "source"), ("status", "status")):
        value = request.args.get(argument, "").strip()
        if value:
            clauses.append(f"{column}=?")
            params.append(value)
    try:
        limit = max(1, min(500, int(request.args.get("limit", "100"))))
    except ValueError:
        return jsonify({"error": "limit deve ser numérico."}), 400
    if not _is_admin():
        clauses.append("created_by=?")
        params.append(int(_current_user()["id"]))
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    connection = connect()
    try:
        rows = connection.execute(
            "SELECT * FROM import_jobs" + where + " ORDER BY id DESC LIMIT ?",
            [*params, limit],
        ).fetchall()
    finally:
        connection.close()
    return jsonify({"jobs": [_job_payload(row) for row in rows], "count": len(rows)})


@app.get("/api/import-jobs/latest")
def latest_import_jobs():
    connection = connect()
    try:
        owner_sql, owner_params = _owner_condition()
        batch = connection.execute(
            "SELECT * FROM import_batches WHERE 1=1" + owner_sql + " ORDER BY id DESC LIMIT 1",
            owner_params,
        ).fetchone()
        if batch is None:
            return jsonify({"batch": None, "jobs": {}, "ready": False})
        readiness = _batch_readiness(connection, batch)
    finally:
        connection.close()
    return jsonify({"batch": _batch_payload(batch), **readiness})


@app.get("/api/import-health")
def import_health():
    """Operational health of the latest import cycle visible to the caller."""

    connection = connect()
    try:
        owner_sql, owner_params = _owner_condition()
        batch = connection.execute(
            "SELECT * FROM import_batches WHERE 1=1" + owner_sql + " ORDER BY id DESC LIMIT 1",
            owner_params,
        ).fetchone()
        if batch is None:
            return jsonify({
                "batch": None,
                "summary": {
                    "required": len(REQUIRED_IMPORT_SOURCES), "completed": 0,
                    "processing": 0, "waiting": 0, "failed": 0,
                    "missing": len(REQUIRED_IMPORT_SOURCES), "progress_percent": 0,
                },
                "sources": [],
                "alerts": ["Nenhum ciclo de importação foi iniciado."],
            })

        latest = _latest_jobs_for_batch(connection, int(batch["id"]))
        now = datetime.now(timezone.utc)
        sources: list[dict[str, Any]] = []
        for source in REQUIRED_IMPORT_SOURCES:
            job = latest.get(source)
            if job is None:
                sources.append({
                    "source": source, "status": "MISSING", "status_label": "Arquivo pendente",
                    "processed_rows": 0, "inserted_rows": 0, "duplicate_rows": 0,
                    "error_rows": 0, "total_rows": 0, "progress_percent": 0,
                    "duration_seconds": 0, "stale": False,
                    "action_recommended": _import_health_action("MISSING"),
                })
                continue

            payload = _job_payload(job)
            status = str(job["status"] or "QUEUED")
            started_at = _timestamp_utc(job.get("started_at") or job.get("created_at"))
            finished_at = _timestamp_utc(job.get("finished_at"))
            updated_at = _timestamp_utc(job.get("heartbeat_at") or job.get("updated_at"))
            duration_end = finished_at or now
            duration_seconds = max(0, int((duration_end - started_at).total_seconds())) if started_at else 0
            age_hours = max(0, (now - updated_at).total_seconds() / 3600) if updated_at else None
            last_event = connection.execute(
                "SELECT message FROM import_job_events WHERE job_id=? ORDER BY id DESC LIMIT 1",
                (job["id"],),
            ).fetchone()
            payload.update({
                "duration_seconds": duration_seconds,
                "last_activity_hours": round(age_hours, 1) if age_hours is not None else None,
                "stale": bool(status in FINISHED_JOB_STATUSES and age_hours is not None and age_hours >= 24),
                "last_message": last_event["message"] if last_event else None,
                "action_recommended": _import_health_action(
                    status, has_workflow=bool(job.get("workflow_run_id"))
                ),
            })
            sources.append(payload)
    finally:
        connection.close()

    completed = sum(item["status"] in FINISHED_JOB_STATUSES for item in sources)
    processing = sum(item["status"] == "PROCESSING" for item in sources)
    waiting = sum(item["status"] in {"STARTING", "QUEUED"} for item in sources)
    failed = sum(item["status"] == "FAILED" for item in sources)
    missing = sum(item["status"] == "MISSING" for item in sources)
    alerts = []
    if failed:
        alerts.append(f"{failed} fonte(s) exigem nova tentativa.")
    if missing:
        alerts.append(f"{missing} fonte(s) ainda não foram enviadas neste ciclo.")
    stale_count = sum(bool(item.get("stale")) for item in sources)
    if stale_count:
        alerts.append(f"{stale_count} fonte(s) foram concluídas há mais de 24 horas.")
    if not alerts and completed == len(REQUIRED_IMPORT_SOURCES):
        alerts.append("Todas as fontes estão prontas para conciliação.")
    elif not alerts:
        alerts.append("O ciclo está em andamento sem falhas registradas.")

    return jsonify({
        "batch": _batch_payload(batch),
        "summary": {
            "required": len(REQUIRED_IMPORT_SOURCES), "completed": completed,
            "processing": processing, "waiting": waiting, "failed": failed, "missing": missing,
            "progress_percent": round(completed * 100 / len(REQUIRED_IMPORT_SOURCES), 1),
        },
        "sources": sources,
        "alerts": alerts,
    })


def _lot_trace_authorized() -> bool:
    modules = set(_current_user().get("modules") or [])
    return "*" in modules or "lot_trace" in modules


@app.get("/api/lot-trace/options")
def lot_trace_search_options():
    if not _lot_trace_authorized():
        return jsonify({"error": "Rastreabilidade de lote não autorizada."}), 403
    try:
        filters = _scoped_filters(request.args.to_dict())
    except PermissionError as error:
        return jsonify({"error": str(error), "code": "SCOPE_FORBIDDEN"}), 403
    search = str(request.args.get("search") or "").strip()[:120]
    options = lot_trace_options(filters, search=search)
    return jsonify({"options": options, "count": len(options)})


@app.get("/api/lot-trace")
def lot_trace():
    if not _lot_trace_authorized():
        return jsonify({"error": "Rastreabilidade de lote não autorizada."}), 403
    product = str(request.args.get("product") or "").strip()[:200]
    product_lot = str(request.args.get("lot") or "").strip()[:100]
    try:
        filters = _scoped_filters(request.args.to_dict())
        result = lot_timeline(product, product_lot, filters)
    except PermissionError as error:
        return jsonify({"error": str(error), "code": "SCOPE_FORBIDDEN"}), 403
    except ValueError as error:
        return jsonify({"error": str(error)}), 400
    try:
        page_number = max(1, int(request.args.get("page", 1)))
        per_page = int(request.args.get("per_page", 50))
    except (TypeError, ValueError):
        page_number, per_page = 1, 50
    if per_page not in {25, 50, 100, 250}:
        per_page = 50
    events = result.get("events") or []
    total = len(events)
    total_pages = (total + per_page - 1) // per_page if total else 0
    if total_pages and page_number > total_pages:
        page_number = total_pages
    offset = (page_number - 1) * per_page
    result["events"] = events[offset:offset + per_page]
    result["pagination"] = {
        "page": page_number, "per_page": per_page, "total": total,
        "total_pages": total_pages, "from": offset + 1 if total else 0,
        "to": min(offset + per_page, total),
    }
    return jsonify(result)


def _requested_batch(connection: Any, data: dict[str, Any]) -> Any:
    owner_sql, owner_params = _owner_condition()
    candidates: set[int] = set()
    for value in data.get("batch_ids") or []:
        candidates.add(int(value))
    job_ids = [int(value) for value in (data.get("job_ids") or [])]
    if job_ids:
        placeholders = ",".join("?" for _ in job_ids)
        for row in connection.execute(
            f"SELECT DISTINCT batch_id FROM import_jobs WHERE id IN ({placeholders})" + owner_sql,
            [*job_ids, *owner_params],
        ):
            if row["batch_id"] is not None:
                candidates.add(int(row["batch_id"]))
    if len(candidates) > 1:
        raise ValueError("Todos os jobs devem pertencer ao mesmo ciclo.")
    if candidates:
        return connection.execute(
            "SELECT * FROM import_batches WHERE id=?" + owner_sql,
            [next(iter(candidates)), *owner_params],
        ).fetchone()
    return connection.execute(
        """SELECT * FROM import_batches
           WHERE status IN ('OPEN','IMPORTING','FAILED','RECONCILIATION_STARTING','RECONCILING')
        """ + owner_sql + " ORDER BY id DESC LIMIT 1",
        owner_params,
    ).fetchone()


@app.post("/api/reconcile")
def reconcile_completed_sources():
    data = request.get_json(silent=True) or {}
    connection = connect()
    try:
        batch = _requested_batch(connection, data)
        if batch is None:
            return jsonify({"error": "Nenhum ciclo de importação foi encontrado."}), 404
        if batch["status"] == "COMPLETED":
            return jsonify({"ok": True, "batch": _batch_payload(batch)}), 200
        readiness = _batch_readiness(connection, batch)
        if not readiness["ready"]:
            return jsonify({
                "error": "A conciliação só pode iniciar após todas as fontes obrigatórias.",
                **readiness,
            }), 409
        if batch["status"] in {"RECONCILIATION_STARTING", "RECONCILING"}:
            return jsonify({"ok": True, "batch": _batch_payload(batch), **readiness}), 202
        claimed = connection.execute(
            """UPDATE import_batches SET status='RECONCILIATION_STARTING',error_message=NULL,
               reconciliation_workflow_run_id=NULL,updated_at=CURRENT_TIMESTAMP
               WHERE id=? AND status=?""",
            (batch["id"], batch["status"]),
        )
        if claimed.rowcount != 1:
            connection.rollback()
            current = connection.execute(
                "SELECT * FROM import_batches WHERE id=?", (batch["id"],)
            ).fetchone()
            return jsonify({"ok": True, "batch": _batch_payload(current), **readiness}), 202
        connection.commit()
    finally:
        connection.close()

    try:
        workflow_run_id = _start_reconciliation_workflow(int(batch["id"]))
    except Exception as error:
        message = _safe_error(error)
        connection = connect()
        try:
            connection.execute(
                """UPDATE import_batches SET status='FAILED',error_message=?,updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='RECONCILIATION_STARTING'""",
                (message, batch["id"]),
            )
            connection.commit()
        finally:
            connection.close()
        app.logger.exception("Could not start reconciliation workflow for batch %s", batch["id"])
        return jsonify({"error": message, "batch_id": batch["id"]}), 503

    connection = connect()
    try:
        connection.execute(
            """UPDATE import_batches SET reconciliation_workflow_run_id=?,
               status=CASE WHEN status='RECONCILIATION_STARTING' THEN 'RECONCILING' ELSE status END,
               updated_at=CURRENT_TIMESTAMP WHERE id=?""",
            (workflow_run_id, batch["id"]),
        )
        connection.commit()
        batch = connection.execute(
            "SELECT * FROM import_batches WHERE id=?", (batch["id"],)
        ).fetchone()
    finally:
        connection.close()
    _audit(
        "RECONCILE", "RECONCILIATION", entity_type="IMPORT_BATCH", entity_id=batch["id"],
        new_value={"workflow_run_id": workflow_run_id, "status": batch["status"]},
    )
    return jsonify({
        "ok": True,
        "workflow_run_id": workflow_run_id,
        "batch": _batch_payload(batch),
        **readiness,
    }), 202


@app.get("/api/reconcile/<int:batch_id>")
def reconciliation_status(batch_id: int):
    connection = connect()
    try:
        owner_sql, owner_params = _owner_condition()
        batch = connection.execute(
            "SELECT * FROM import_batches WHERE id=?" + owner_sql,
            [batch_id, *owner_params],
        ).fetchone()
        if batch is None:
            return jsonify({"error": "Ciclo não encontrado."}), 404
        readiness = _batch_readiness(connection, batch)
    finally:
        connection.close()
    return jsonify({"batch": _batch_payload(batch), **readiness})


@app.get("/api/export/<fmt>/<page_name>")
def export(fmt: str, page_name: str):
    if fmt not in {"csv", "xlsx"} or page_name not in EXPORTABLE_PAGES:
        return jsonify({"error": "Exportação não suportada."}), 404
    user = _current_user()
    modules = set(user.get("modules") or [])
    if page_name not in modules and "*" not in modules:
        return jsonify({"error": "Módulo não autorizado para este perfil."}), 403
    if page_name == "logs" and not has_permission(user, "view_audit"):
        return jsonify({"error": "Trilha de auditoria não autorizada."}), 403
    try:
        filters = _scoped_filters(request.args.to_dict())
    except PermissionError as error:
        return jsonify({"error": str(error), "code": "SCOPE_FORBIDDEN"}), 403
    filters["export"] = "1"
    if page_name == "reports":
        rows = validation_rows(filters=filters)
    elif page_name == "regularization":
        rows = regularization_export_rows(filters)
    else:
        rows = page_records_v2(page_name, filters).get("rows", [])
    columns = list(rows[0]) if rows else []
    if fmt == "csv":
        content = csv_bytes(columns, rows)
        response = content, 200, {
            "Content-Type": "text/csv; charset=utf-8",
            "Content-Disposition": f'attachment; filename="sisdev_{page_name}.csv"',
        }
    elif fmt == "xlsx":
        response = xlsx_bytes(columns, rows), 200, {
            "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "Content-Disposition": f'attachment; filename="sisdev_{page_name}.xlsx"',
        }
    _audit(
        "EXPORT", "EXPORTS", entity_type="PAGE", entity_id=page_name,
        new_value={"format": fmt, "records": len(rows), "filters": filters},
        critical=False,
    )
    return response


@app.get("/")
@app.get("/<path:path>")
def static_site(path: str = "index.html"):
    if path == "api" or path.startswith("api/"):
        return jsonify({"error": "Endpoint não encontrado."}), 404
    target = (STATIC / (path or "index.html")).resolve()
    try:
        target.relative_to(STATIC.resolve())
    except ValueError:
        return jsonify({"error": "Caminho inválido."}), 404
    if not target.is_file():
        target = STATIC / "index.html"
    return send_from_directory(STATIC, target.relative_to(STATIC))
