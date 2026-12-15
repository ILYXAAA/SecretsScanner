from typing import List

from fastapi import APIRouter, Request, Form, Depends, HTTPException, File, UploadFile, BackgroundTasks, Query
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, Response, FileResponse
from sqlalchemy.orm import Session
from sqlalchemy import func
from datetime import datetime, timedelta
from pathlib import Path
import urllib.parse
import uuid
import json
import httpx
import asyncio
import logging
import html
import gzip
import base64
from config import get_full_url, MICROSERVICE_URL, APP_HOST, APP_PORT, HUB_TYPE, get_auth_headers
from models import Project, Scan, Secret, ForbiddenViolation
from services.auth import get_current_user
from services.database import get_db, sanitize_string, SessionLocal
from services.microservice_client import check_microservice_health
from utils.ci_hash import build_hash_from_ci, normalize_path_for_ci_hash
from utils.project_name import ci_project_name
from utils.html_report_generator import generate_html_report, attachment_content_disposition
from utils.forbidden_html_report_generator import generate_forbidden_html_report
from services.templates import templates
from services.forbidden_scan_processing import (
    apply_violation_status,
    is_forbidden_callback,
    normalize_scan_type,
    process_forbidden_results_background,
    propagate_violation_status_to_newer_scans,
    update_forbidden_scan_counters,
    load_latest_violation_decisions_by_hash,
)
import time
logger = logging.getLogger("main")
user_logger = logging.getLogger("user_actions")

router = APIRouter()

AUTO_REFUTED_PREFIX = "auto: refuted in "


def get_ci_project_name(db: Session, project_name: str) -> str:
    """Project name for hash_from_ci: derived from the entity's repo URL, not from its name."""
    project = db.query(Project).filter(Project.name == project_name).first()
    if project and project.repo_url:
        try:
            return ci_project_name(project.repo_url)
        except ValueError:
            pass
    return project_name or ""


def build_auto_refuted_comment(origin_project: str, origin_scan_id: str, original_comment) -> str:
    """Comment for a Refuted decision inherited from another entity."""
    original_comment = original_comment or ""
    if original_comment.startswith(AUTO_REFUTED_PREFIX):
        return original_comment  # already points to the original source
    label = f"{AUTO_REFUTED_PREFIX}{origin_project} / scan {origin_scan_id}"
    return f"{label}. {original_comment}" if original_comment else label


def decompress_callback_data(payload: dict) -> dict:
    """Decompress callback data if it's compressed"""
    try:
        if payload.get("compressed", False):
            compressed_b64 = payload.get("data", "")
            original_size = payload.get("original_size", 0)
            compressed_size = payload.get("compressed_size", 0)
            
            compressed_data = base64.b64decode(compressed_b64.encode('ascii'))
            
            decompressed_data = gzip.decompress(compressed_data)
            
            decompressed_json = decompressed_data.decode('utf-8')
            original_payload = json.loads(decompressed_json)
            
            logger.info(f"📥 Получены сжатые данные. Оригинал: '{original_size / 1024:.2f} KB'. Сжато: '{compressed_size / 1024:.2f} KB'")
            # logger.info(f"   ")
            # logger.info(f"   ")
            #logger.info(f"   Экономия: {(1 - compressed_size / original_size) * 100:.1f}%")
            
            return original_payload
        else:
            return payload
            
    except Exception as e:
        logger.error(f"❌ Ошибка декомпрессии данных: {e}")
        raise ValueError(f"Failed to decompress callback data: {e}")

def get_scan_statistics(db: Session, scan_id: str):
    """Get high and potential secret counts for a scan"""
    try:
        high_count = db.query(func.count(Secret.id)).filter(
            Secret.scan_id == scan_id,
            Secret.severity == "High",
            Secret.is_exception == False
        ).scalar() or 0

        potential_count = db.query(func.count(Secret.id)).filter(
            Secret.scan_id == scan_id,
            Secret.severity == "Potential",
            Secret.is_exception == False
        ).scalar() or 0

        return high_count, potential_count

    except Exception:
        logger.critical(
            f"Ошибка при подсчёте статистики скана scan_id='{scan_id}'",
            exc_info=True
        )
        # Возвращаем безопасные значения, чтобы не ломать вызывающий код
        return 0, 0

def normalize_file_path(file_path: str, repo_url: str) -> str:
    """Normalize file path by removing repo URL if present"""
    if not file_path or not repo_url:
        return file_path
    
    # Remove trailing slash from repo_url
    repo_url = repo_url.rstrip('/')
    
    # If file_path contains the repo_url, extract just the file path
    if repo_url in file_path:
        # Find the position after repo_url
        repo_end = file_path.find(repo_url) + len(repo_url)
        # Extract everything after repo_url, removing leading slashes
        path_part = file_path[repo_end:].lstrip('/')
        return '/' + path_part if path_part else file_path
    
    # If it doesn't start with '/', add it
    if not file_path.startswith('/'):
        file_path = '/' + file_path
    
    return file_path

MANUAL_SECRET_SUFFIX = " (добавлен вручную, см. context)"


def normalize_export_status(status) -> str:
    if not status or status == "null":
        return "No status"
    return status


def secret_filename_from_path(path: str) -> str:
    if not path:
        return ""
    return path.replace("\\", "/").split("/")[-1]


def has_export_filters(status_filters, severity_filters, type_filters, search) -> bool:
    return bool(status_filters or severity_filters or type_filters or search)


def secret_matches_export_filters(secret, status_filters, severity_filters, type_filters, search) -> bool:
    status = normalize_export_status(secret.status)
    if status_filters and status not in status_filters:
        return False
    if severity_filters and (secret.severity or "") not in severity_filters:
        return False
    if type_filters and (secret.type or "") not in type_filters:
        return False
    if search:
        term = search.lower()
        secret_value = (secret.secret or "").lower()
        filename = secret_filename_from_path(secret.path or "").lower()
        if term not in secret_value and term not in filename:
            return False
    return True


def get_secrets_for_export(
    db,
    scan_id: str,
    status_filters=None,
    severity_filters=None,
    type_filters=None,
    search: str = "",
):
    status_filters = status_filters or []
    severity_filters = severity_filters or []
    type_filters = type_filters or []
    search = search or ""

    query = db.query(Secret).filter(Secret.scan_id == scan_id)
    if not has_export_filters(status_filters, severity_filters, type_filters, search):
        query = query.filter(Secret.is_exception == False)

    secrets = query.order_by(
        Secret.severity == "Potential",
        Secret.path,
        Secret.line,
    ).all()

    if not has_export_filters(status_filters, severity_filters, type_filters, search):
        return secrets

    if not status_filters or not severity_filters or not type_filters:
        return []

    return [
        secret for secret in secrets
        if secret_matches_export_filters(
            secret, status_filters, severity_filters, type_filters, search
        )
    ]


HTML_REPORT_MAX_ITEMS = 15000  # max findings in one HTML report (secrets or violations)
REPORT_REFUTED_LIMIT = HTML_REPORT_MAX_ITEMS
_ORIGIN_LOOKUP_CHUNK = 500


def get_refuted_secrets_for_report(
    db,
    scan_id: str,
    status_filters=None,
    severity_filters=None,
    type_filters=None,
    search: str = "",
):
    """Refuted findings that are always added to the HTML report (hidden there by default).

    The status filter is ignored on purpose: refuted findings are included even when
    "Refuted" was not selected on the page. Severity/type/search filters still apply,
    with the same semantics as get_secrets_for_export.
    Returns (secrets, total_refuted_count).
    """
    status_filters = status_filters or []
    severity_filters = severity_filters or []
    type_filters = type_filters or []
    search = search or ""

    secrets = db.query(Secret).filter(
        Secret.scan_id == scan_id,
        Secret.status == "Refuted",
    ).order_by(Secret.refuted_at.desc(), Secret.path, Secret.line).all()

    if has_export_filters(status_filters, severity_filters, type_filters, search):
        if not severity_filters or not type_filters:
            return [], 0
        secrets = [
            secret for secret in secrets
            if secret_matches_export_filters(secret, [], severity_filters, type_filters, search)
        ]

    return secrets[:REPORT_REFUTED_LIMIT], len(secrets)


def get_refutation_origins(db, scan, secrets) -> dict:
    """Find the scan (commit) in which each refuted secret was refuted.

    A refutation is propagated to newer scans by hash_from_ci together with the
    original refuted_at, so the origin is the earliest scan of the project holding
    the same hash with the same refuted_at. Secrets without hash_from_ci or
    refuted_at are skipped (origin unknown).
    Returns {secret_id: {"scan_id", "commit", "date"}}.
    """
    refuted = [
        secret for secret in secrets
        if normalize_export_status(secret.status) == "Refuted" and secret.hash_from_ci and secret.refuted_at
    ]
    if not refuted or not scan:
        return {}

    hashes = list({secret.hash_from_ci for secret in refuted})
    earliest = {}
    for start in range(0, len(hashes), _ORIGIN_LOOKUP_CHUNK):
        chunk = hashes[start:start + _ORIGIN_LOOKUP_CHUNK]
        rows = db.query(
            Secret.hash_from_ci, Secret.refuted_at, Scan.id, Scan.repo_commit, Scan.completed_at, Scan.started_at
        ).join(Scan, Secret.scan_id == Scan.id).filter(
            Scan.project_name == scan.project_name,
            Secret.status == "Refuted",
            Secret.hash_from_ci.in_(chunk),
            Secret.refuted_at.is_not(None),
        ).all()
        for hash_value, refuted_at, origin_scan_id, commit, completed_at, started_at in rows:
            scan_date = completed_at or started_at
            if scan_date is None:
                continue
            key = (hash_value, refuted_at)
            current = earliest.get(key)
            if current is None or scan_date < current["date"]:
                earliest[key] = {"scan_id": origin_scan_id, "commit": commit or "", "date": scan_date}

    return {
        secret.id: earliest[(secret.hash_from_ci, secret.refuted_at)]
        for secret in refuted
        if (secret.hash_from_ci, secret.refuted_at) in earliest
    }


_MASK_CHAR = "*"
_MASK_PERIOD = 6        # в каждом блоке из 6 символов ...
_MASK_VISIBLE = 4       # ... первые 4 видны, оставшиеся 2 скрыты
_MASK_SHORT_LEN = 8     # короче — оставляем только первый/последний символ


def mask_secret(value: str) -> str:
    """Partially mask a secret so it stays recognizable but not usable.

    secret_password1!2 -> secr**_pas**ord1**
    Short values (< 8 chars) keep only the first and last character.
    """
    if not value:
        return ""
    length = len(value)
    if length < _MASK_SHORT_LEN:
        if length <= 3:
            return value[0] + _MASK_CHAR * (length - 1)
        return value[0] + _MASK_CHAR * (length - 2) + value[-1]
    return "".join(
        _MASK_CHAR if index % _MASK_PERIOD >= _MASK_VISIBLE else char
        for index, char in enumerate(value)
    )


def sanitize_repo_url(repo_url: str) -> str:
    """Drop credentials (user:token@) from a repository URL."""
    if not repo_url:
        return ""
    try:
        parsed = urllib.parse.urlsplit(repo_url)
    except ValueError:
        return repo_url
    if parsed.username or parsed.password:
        host = parsed.hostname or ""
        if parsed.port:
            host = f"{host}:{parsed.port}"
        parsed = parsed._replace(netloc=host)
    return urllib.parse.urlunsplit(parsed)


def build_scan_export_info(scan, project=None) -> dict:
    """Repository/commit metadata for the JSON export header."""
    return {
        "scan_id": scan.id,
        "project_name": scan.project_name or "",
        "repo_url": sanitize_repo_url(project.repo_url if project else ""),
        "ref_type": scan.ref_type or "",
        "ref": scan.ref or "",
        "commit": scan.repo_commit or "",
    }


def build_secret_export_item(secret, project_name: str = "") -> dict:
    """Serialize a Secret for JSON file export."""
    path = secret.path or ""
    line_number = secret.line or 0
    secret_value = secret.secret or ""
    return {
        "result_hash": secret.hash_from_ci or build_hash_from_ci(
            project_name, path, secret_value, line_number
        ),
        "path": normalize_path_for_ci_hash(path),
        "line_number": line_number,
        "secret": mask_secret(secret_value),
        "severity": secret.severity or "",
        "score": round(float(secret.confidence), 4) if secret.confidence is not None else 1.0,
        "context": secret.context or "",
        "status": normalize_export_status(secret.status),
    }


def build_secret_dict(secret, previous_status=None, previous_scan_date=None, project_name: str = ""):
    """Serialize a Secret ORM object to a frontend dict."""
    return {
        "id": secret.id,
        "path": secret.path or "",
        "line": secret.line or 0,
        "secret": secret.secret or "",
        "hash_from_ci": secret.hash_from_ci or build_hash_from_ci(
            project_name,
            secret.path or "",
            secret.secret or "",
            secret.line or 0,
        ),
        "context": secret.context or "",
        "severity": secret.severity or "",
        "type": secret.type or "",
        "confidence": float(secret.confidence) if secret.confidence is not None else 1.0,
        "status": secret.status or "No status",
        "is_exception": bool(secret.is_exception),
        "exception_comment": secret.exception_comment or "",
        "refuted_at": secret.refuted_at.strftime('%Y-%m-%d %H:%M') if secret.refuted_at else None,
        "confirmed_by": secret.confirmed_by if secret.confirmed_by else None,
        "refuted_by": secret.refuted_by if secret.refuted_by else None,
        "previous_status": previous_status or None,
        "previous_scan_date": previous_scan_date,
    }

def build_secrets_data_list(db, scan_id, include_previous_status=False, scan=None, project_name=None):
    """Build secrets_data list for a scan."""
    entity_name = project_name
    project_name = get_ci_project_name(db, entity_name) if entity_name else None
    all_secrets_query = db.query(Secret).filter(Secret.scan_id == scan_id).order_by(
        Secret.severity == 'Potential',
        Secret.path,
        Secret.line
    ).all()

    previous_decisions_by_hash = {}
    previous_scan_dates = {}

    if include_previous_status and scan and project_name:
        if all_secrets_query and len(all_secrets_query) < 500:
            hash_values = {
                secret.hash_from_ci or build_hash_from_ci(
                    project_name,
                    secret.path or "",
                    secret.secret or "",
                    secret.line or 0,
                )
                for secret in all_secrets_query
            }
            previous_decisions_by_hash = load_latest_secret_decisions_by_hash(
                db, entity_name, scan_id, hash_values
            )

        previous_scans = db.query(Scan.id, Scan.completed_at).filter(
            Scan.project_name == entity_name,
            Scan.id != scan_id,
            Scan.completed_at < scan.completed_at
        ).order_by(Scan.completed_at.desc()).all()
        previous_scan_dates = {scan_info.id: scan_info.completed_at for scan_info in previous_scans}

    secrets_data = []
    for secret in all_secrets_query:
        previous_status = None
        previous_scan_date = None

        if include_previous_status and previous_decisions_by_hash:
            secret_hash = secret.hash_from_ci or build_hash_from_ci(
                project_name or "",
                secret.path or "",
                secret.secret or "",
                secret.line or 0,
            )
            prev_secret = previous_decisions_by_hash.get(secret_hash)
            if prev_secret:
                previous_status = prev_secret.status
                prev_date = previous_scan_dates.get(prev_secret.scan_id)
                if prev_date:
                    previous_scan_date = prev_date.strftime('%Y-%m-%d %H:%M')

        secrets_data.append(
            build_secret_dict(secret, previous_status, previous_scan_date, project_name or "")
        )

    return secrets_data

@router.post("/project/{project_name}/scan")
async def start_scan(request: Request, project_name: str, ref_type: str = Form(...), 
                    ref: str = Form(...), scan_type: str = Form("secrets"),
                    current_user: str = Depends(get_current_user), _: bool = Depends(get_current_user), db: Session = Depends(get_db)):
    project = db.query(Project).filter(Project.name == project_name).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    
    normalized_scan_type = normalize_scan_type(scan_type)
    
    # Check microservice health
    if not await check_microservice_health():
        return RedirectResponse(url=get_full_url(f"project/{project_name}?error=microservice_unavailable"), status_code=302)
    
    # Create scan record with 'pending' status
    scan_id = str(uuid.uuid4())
    scan = Scan(
        id=scan_id, 
        project_name=project_name, 
        ref_type=ref_type, 
        ref=ref, 
        status="pending",
        started_by=current_user,
        scan_type=normalized_scan_type,
    )
    db.add(scan)
    db.commit()
    user_logger.info(
        f"User '{current_user}' started {normalized_scan_type} scan for project '{project_name}' ({ref_type}: {ref})"
    )
    
    # Start scan via microservice - ИСПРАВЛЕН callback URL
    callback_url = f"http://{APP_HOST}:{APP_PORT}/get_results/{project_name}/{scan_id}"
    microservice_endpoint = "/forbidden_check" if normalized_scan_type == "forbidden" else "/scan"
    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(f"{MICROSERVICE_URL}{microservice_endpoint}", json={
                "ProjectName": project_name,
                "RepoUrl": project.repo_url,
                "RefType": ref_type,
                "Ref": ref,
                "CallbackUrl": callback_url
            }, headers=get_auth_headers(), timeout=30.0)
            
            # Parse JSON response regardless of status code
            try:
                result = response.json()
            except:
                # If JSON parsing fails, treat as generic HTTP error
                scan.status = "failed"
                db.commit()
                return RedirectResponse(url=get_full_url(f"project/{project_name}?error=microservice_invalid_response"), status_code=302)
            
            if response.status_code == 200 and result.get("status") == "accepted":
                # Success - update scan status to running
                scan.status = "running"
                scan.ref = result.get("Ref", ref)  # Use resolved ref from microservice
                db.commit()
                return RedirectResponse(url=get_full_url(f"scan/{scan_id}"), status_code=302)
            else:
                # Microservice returned an error (could be 400, 500, etc.)
                scan.status = "failed"
                db.commit()
                error_msg = result.get("message", "Unknown error from microservice")
                # URL encode the error message to handle special characters
                encoded_error = urllib.parse.quote(error_msg)
                return RedirectResponse(url=get_full_url(f"project/{project_name}?error={encoded_error}"), status_code=302)
                
    except httpx.TimeoutException:
        scan.status = "failed"
        db.commit()
        return RedirectResponse(url=get_full_url(f"project/{project_name}?error=microservice_timeout"), status_code=302)
    except Exception as e:
        scan.status = "failed"
        db.commit()
        return RedirectResponse(url=get_full_url(f"project/{project_name}?error=microservice_connection_error"), status_code=302)

@router.post("/project/{project_name}/local-scan")
async def start_local_scan(request: Request, project_name: str, 
                          commit: str = Form(...), zip_file: UploadFile = File(...),
                          scan_type: str = Form("secrets"),
                          _: bool = Depends(get_current_user), current_user: str = Depends(get_current_user), db: Session = Depends(get_db)):
    project = db.query(Project).filter(Project.name == project_name).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    
    normalized_scan_type = normalize_scan_type(scan_type)
    
    # Check microservice health
    if not await check_microservice_health():
        return RedirectResponse(url=get_full_url(f"project/{project_name}?error=microservice_unavailable"), status_code=302)
    
    # Validate file type
    if not zip_file.filename.endswith('.zip'):
        return RedirectResponse(url=get_full_url(f"project/{project_name}?error=invalid_file_format"), status_code=302)
    
    # Create scan record
    scan_id = str(uuid.uuid4())
    scan = Scan(
        id=scan_id, 
        project_name=project_name, 
        ref_type="Commit", 
        ref=commit, 
        repo_commit=commit,
        status="pending",
        started_by=current_user,
        scan_type=normalized_scan_type,
    )
    db.add(scan)
    db.commit()
    user_logger.info(
        f"User '{current_user}' started local {normalized_scan_type} scan for project '{project_name}' (commit: {commit})"
    )
    
    # Prepare callback URL - ИСПРАВЛЕН
    callback_url = f"http://{APP_HOST}:{APP_PORT}/get_results/{project_name}/{scan_id}"
    microservice_endpoint = "/local_forbidden_check" if normalized_scan_type == "forbidden" else "/local_scan"
    
    try:
        # Read file content BEFORE creating the request
        file_content = await zip_file.read()
        
        # Reset file pointer and create new file-like object
        from io import BytesIO
        file_obj = BytesIO(file_content)
        
        # Create form data
        files = {
            'zip_file': (zip_file.filename, file_obj, 'application/zip')
        }
        data = {
            'ProjectName': project_name,
            'RepoUrl': project.repo_url,
            'CallbackUrl': callback_url,
            'RefType': 'Commit',
            'Ref': commit
        }
        
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.post(
                f"{MICROSERVICE_URL}{microservice_endpoint}",
                files=files, headers=get_auth_headers(),
                data=data
            )
            
            try:
                result = response.json()
            except:
                scan.status = "failed"
                scan.error_message = "Invalid response from microservice"
                db.commit()
                return RedirectResponse(url=get_full_url(f"project/{project_name}?error=microservice_invalid_response"), status_code=302)
            
            if response.status_code == 200 and result.get("status") == "accepted":
                scan.status = "running"
                db.commit()
                return RedirectResponse(url=get_full_url(f"scan/{scan_id}"), status_code=302)
            else:
                scan.status = "failed"
                scan.error_message = result.get("message", "Unknown error")
                db.commit()
                error_msg = result.get("message", "Unknown error from microservice")
                encoded_error = urllib.parse.quote(error_msg)
                return RedirectResponse(url=get_full_url(f"project/{project_name}?error={encoded_error}"), status_code=302)
                
    except httpx.TimeoutException:
        scan.status = "failed"
        scan.error_message = "Microservice timeout"
        db.commit()
        return RedirectResponse(url=get_full_url(f"project/{project_name}?error=microservice_timeout"), status_code=302)
    except Exception as e:
        scan.status = "failed"
        scan.error_message = str(e)
        db.commit()
        return RedirectResponse(url=get_full_url(f"project/{project_name}?error=local_scan_failed"), status_code=302)

@router.get("/scan/{scan_id}", response_class=HTMLResponse)
async def scan_status(request: Request, scan_id: str, current_user: str = Depends(get_current_user), db: Session = Depends(get_db)):
    scan = db.query(Scan).filter(Scan.id == scan_id).first()
    if not scan:
        raise HTTPException(status_code=404, detail="Scan not found")

    callback_url = f"http://{APP_HOST}:{APP_PORT}/get_results/{scan.project_name}/{scan_id}"
    
    return templates.TemplateResponse("scan_status.html", {
        "request": request,
        "scan": scan,
        "current_user": current_user,
        "scan_type": normalize_scan_type(scan.scan_type),
        "callback_url": callback_url,
    })

@router.get("/api/scan/{scan_id}/status")
async def get_scan_status(
    scan_id: str,
    _: bool = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get current scan status with statistics"""
    try:
        scan = db.query(Scan).filter(Scan.id == scan_id).first()
        if not scan:
            raise HTTPException(status_code=404, detail="Scan not found")
        
        # Get statistics if scan is completed
        high_count = 0
        potential_count = 0
        if scan.status == 'completed':
            high_count, potential_count = get_scan_statistics(db, scan_id)
        
        return {
            "scan_id": scan.id,
            "project_name": scan.project_name,
            "status": scan.status,
            "scan_type": normalize_scan_type(scan.scan_type),
            "ref_type": scan.ref_type,
            "ref": scan.ref,
            "commit": scan.repo_commit,
            "started_at": scan.started_at.strftime('%Y-%m-%d %H:%M') if scan.started_at else None,
            "completed_at": scan.completed_at.strftime('%Y-%m-%d %H:%M') if scan.completed_at else None,
            "high_count": high_count,
            "potential_count": potential_count,
            "violations_count": scan.violations_count or 0,
            "forbidden_passed": scan.forbidden_passed,
            "files_scanned": scan.files_scanned,
            "excluded_files_count": scan.excluded_files_count
        }
    
    except HTTPException:
        raise
    except Exception:
        logger.critical(
            f"Ошибка при получении статуса скана scan_id='{scan_id}'",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail="Internal server error")

_HASH_LOOKUP_CHUNK_SIZE = 500


def load_latest_secret_decisions_by_hash(
    db_session: Session,
    project_name: str,
    exclude_scan_id: str,
    hash_values: set,
) -> dict:
    """Latest decision per hash_from_ci.

    Priority: the latest Refuted/Confirmed decision within the entity's own scans;
    if there is none, the latest Refuted decision from any other entity (the
    hash already includes the CI project name, so it is repo-specific). Foreign
    decisions carry `_origin = (entity_name, scan_id)`.
    """
    if not hash_values:
        return {}

    decisions = {}
    hash_list = list(hash_values)

    for i in range(0, len(hash_list), _HASH_LOOKUP_CHUNK_SIZE):
        chunk = hash_list[i:i + _HASH_LOOKUP_CHUNK_SIZE]
        rows = (
            db_session.query(Secret)
            .join(Scan, Secret.scan_id == Scan.id)
            .filter(
                Scan.project_name == project_name,
                Scan.id != exclude_scan_id,
                Scan.status == "completed",
                Scan.completed_at.isnot(None),
                Secret.hash_from_ci.in_(chunk),
                Secret.status.in_(("Refuted", "Confirmed")),
            )
            .order_by(Scan.completed_at.desc())
            .all()
        )

        for secret in rows:
            if secret.hash_from_ci and secret.hash_from_ci not in decisions:
                decisions[secret.hash_from_ci] = secret

        missing = [h for h in chunk if h not in decisions]
        if not missing:
            continue

        foreign_rows = (
            db_session.query(Secret, Scan.project_name, Scan.id)
            .join(Scan, Secret.scan_id == Scan.id)
            .filter(
                Scan.project_name != project_name,
                Scan.status == "completed",
                Scan.completed_at.isnot(None),
                Secret.hash_from_ci.in_(missing),
                Secret.status == "Refuted",
            )
            .order_by(Scan.completed_at.desc())
            .all()
        )

        for secret, origin_project, origin_scan_id in foreign_rows:
            if secret.hash_from_ci and secret.hash_from_ci not in decisions:
                secret._origin = (origin_project, origin_scan_id)
                decisions[secret.hash_from_ci] = secret

    return decisions


async def process_scan_results_background(scan_id: str, data: dict, db_session: Session):
    """Background task для обработки результатов сканирования"""
    start_time = datetime.now()
    
    try:
        # Поиск скана в БД
        scan = db_session.query(Scan).filter(Scan.id == scan_id).first()
        if not scan:
            logger.error(f"❌ Скан не найден в БД: '{scan_id}'")
            return
        
        project_name = scan.project_name
        ci_project = get_ci_project_name(db_session, project_name)
        logger.info(f"🔍 Текущий статус скана '{scan_id}': {scan.status}")

        # Check if scan completed with error
        if data.get("Status") == "Error":
            scan.status = "failed"
            scan.completed_at = datetime.now()
            error_message = data.get("Message", "Unknown error occurred during scanning")
            logger.error(f"💥 Скан '{scan_id}' завершился с ошибкой: {error_message}")
            scan.error_message = error_message
            if data.get("RepoCommit"):
                scan.repo_commit = data.get("RepoCommit")
            db_session.commit()
            
            #processing_time = (datetime.now() - start_time).total_seconds()
            #logger.info(f"⏱️ Обработка ошибки скана {scan_id} заняла {processing_time:.2f} секунд")
            return

        # Handle partial results
        if data.get("Status") == "partial":
            files_scanned = data.get("AllFiles", 0)
            excluded_files_count = data.get("FilesExcluded", 0)
            excluded_files_list = data.get("SkippedFiles", "")

            scan.files_scanned = files_scanned
            scan.excluded_files_count = excluded_files_count
            scan.excluded_files_list = excluded_files_list
            db_session.commit()
            logger.info(f"📊 Частичные результаты для scan '{scan_id}': {files_scanned} файлов просканировано")
            return

        # Handle complete results
        if data.get("Status") == "completed":
            logger.info(f"🎉 Скан '{scan_id}' завершен успешно")

            # Обновляем основную информацию о скане
            scan.status = "completed"
            # Обновляем repo_commit только если пришло непустое значение (для локальных сканов оно уже установлено)
            if data.get("RepoCommit"):
                scan.repo_commit = data.get("RepoCommit")
            scan.completed_at = datetime.now()
            scan.files_scanned = data.get("AllFiles")
            scan.excluded_files_count = data.get("FilesExcluded")
            scan.excluded_files_list = data.get("SkippedFiles")
            
            # Обработка данных о языках программирования
            detected_languages = data.get("DetectedLanguages", {})
            if detected_languages:
                scan.detected_languages = json.dumps(detected_languages, ensure_ascii=False)
                logger.info(f"🔍 Обнаружено языков: {len(detected_languages)}")
            
            # Обработка данных о фреймворках
            detected_frameworks = data.get("DetectedFrameworks", {})
            if detected_frameworks:
                scan.detected_frameworks = json.dumps(detected_frameworks, ensure_ascii=False)
                logger.info(f"🎯 Обнаружено фреймворков: {len(detected_frameworks)}")

            db_session.commit()
            
            logger.info(f"📂 Итого файлов просканировано: '{scan.files_scanned}'. Пропущено по правилам: '{scan.excluded_files_count}'")
            logger.info(f"🔗 Commit: '{scan.repo_commit}'")
            
            # Clear existing secrets for this scan
            existing_secrets_count = db_session.query(func.count(Secret.id)).filter(Secret.scan_id == scan_id).scalar()
            if existing_secrets_count > 0:
                logger.info(f"🗑️ Удаляем {existing_secrets_count} существующих секретов для scan '{scan_id}'")
                db_session.query(Secret).filter(Secret.scan_id == scan_id).delete()
                db_session.commit()
            
            results = data.get("Results", [])
            logger.info(f"🔍 Получено {len(results)} новых секретов для обработки")
            
            # Ручные секреты переносим только из последнего завершённого скана
            most_recent_scan = db_session.query(Scan).filter(
                Scan.project_name == project_name,
                Scan.id != scan_id,
                Scan.completed_at.is_not(None)
            ).order_by(Scan.completed_at.desc()).first()

            manual_secrets = []
            if most_recent_scan:
                manual_secrets = db_session.query(Secret).filter(
                    Secret.scan_id == most_recent_scan.id,
                    Secret.secret.like("% (добавлен вручную, см. context)")
                ).all()
                logger.info(f"📝 Найдено {len(manual_secrets)} ручных секретов из предыдущего скана")
            
            # Обрабатываем секреты батчами
            batch_size = 1000
            total_processed = 0
            batch_processing_start = datetime.now()

            # Счетчики для статистики применения статусов
            statuses_applied = {"Refuted": 0, "Confirmed": 0, "No status": 0}

            for i in range(0, len(results), batch_size):
                batch_start = datetime.now()
                batch = results[i:i + batch_size]
                batch_secrets = []

                logger.info(f"🔄 Обрабатываем батч {i//batch_size + 1}/{(len(results) + batch_size - 1)//batch_size} ({len(batch)} секретов)")

                batch_hash_values = set()
                for result in batch:
                    batch_hash_values.add(
                        build_hash_from_ci(
                            ci_project,
                            sanitize_string(result.get("path", "")),
                            sanitize_string(result.get("secret", "")),
                            result.get("line", 0),
                        )
                    )

                mapping_start = datetime.now()
                previous_decisions_by_hash = load_latest_secret_decisions_by_hash(
                    db_session, project_name, scan_id, batch_hash_values
                )
                mapping_time = (datetime.now() - mapping_start).total_seconds()
                logger.info(
                    f"🗺️ Загружено {len(previous_decisions_by_hash)} решений по hash_from_ci "
                    f"за {mapping_time:.2f} секунд"
                )

                # Обработка секретов в батче
                for j, result in enumerate(batch):
                    try:
                        path = sanitize_string(result.get("path", ""))
                        line = result.get("line", 0)
                        secret_value = sanitize_string(result.get("secret", ""))
                        secret_hash = build_hash_from_ci(ci_project, path, secret_value, line)
                        most_recent_secret = previous_decisions_by_hash.get(secret_hash)

                        # Apply the most recent decision
                        if most_recent_secret:
                            if most_recent_secret.status == "Refuted":
                                is_exception = True
                                status = "Refuted"
                                exception_comment = most_recent_secret.exception_comment
                                origin = getattr(most_recent_secret, "_origin", None)
                                if origin:
                                    exception_comment = build_auto_refuted_comment(
                                        origin[0], origin[1], exception_comment
                                    )
                                refuted_at = most_recent_secret.refuted_at
                                statuses_applied["Refuted"] += 1
                            elif most_recent_secret.status == "Confirmed":
                                is_exception = False
                                status = "Confirmed"
                                exception_comment = None
                                refuted_at = None
                                statuses_applied["Confirmed"] += 1
                            else:
                                is_exception = False
                                status = "No status"
                                exception_comment = None
                                refuted_at = None
                                statuses_applied["No status"] += 1
                            severity = most_recent_secret.severity
                        else:
                            is_exception = False
                            status = "No status"
                            exception_comment = None
                            refuted_at = None
                            severity = result.get("severity", result.get("Severity", "High"))
                            statuses_applied["No status"] += 1

                        secret = Secret(
                            scan_id=scan_id,
                            path=path,
                            line=line,
                            secret=secret_value,
                            hash_from_ci=secret_hash,
                            context=sanitize_string(result.get("context", "")),
                            severity=severity,
                            confidence=result.get("confidence", result.get("Confidence", 1.0)),
                            type=sanitize_string(result.get("Type", result.get("type", "Unknown"))),
                            is_exception=is_exception,
                            exception_comment=sanitize_string(exception_comment) if exception_comment else None,
                            status=status,
                            refuted_at=refuted_at,
                            confirmed_by=most_recent_secret.confirmed_by if most_recent_secret else None,
                            refuted_by=most_recent_secret.refuted_by if most_recent_secret else None,
                        )
                        batch_secrets.append(secret)
                    except Exception as e:
                        logger.error(f"❌ Ошибка при создании объекта Secret для секрета {j} в батче {i//batch_size + 1}: {type(e).__name__}: {e}")
                        continue
                
                # Сохраняем батч
                if batch_secrets:  # Только если есть что сохранять
                    db_session.add_all(batch_secrets)
                    db_session.commit()
                    total_processed += len(batch_secrets)
                    
                    batch_time = (datetime.now() - batch_start).total_seconds()
                    logger.info(f"✅ Батч {i//batch_size + 1} обработан за {batch_time:.2f} секунд ({len(batch_secrets)} секретов)")
                else:
                    logger.warning(f"⚠️ Батч {i//batch_size + 1} пуст - нечего сохранять")
            
            batch_processing_time = (datetime.now() - batch_processing_start).total_seconds()
            logger.info(f"📦 Все батчи обработаны за {batch_processing_time:.2f} секунд (итого: {total_processed} секретов)")

            # Логируем статистику применения статусов
            if total_processed > 0:
                total_statuses_applied = statuses_applied["Refuted"] + statuses_applied["Confirmed"]
                logger.info(f"📊 Статистика применения статусов:")
                logger.info(f"   ✅ Refuted (исключения): {statuses_applied['Refuted']}")
                logger.info(f"   ✅ Confirmed (подтвержденные): {statuses_applied['Confirmed']}")
                logger.info(f"   🆕 No status (новые): {statuses_applied['No status']}")
                logger.info(f"   📈 Всего применено из истории: {total_statuses_applied}/{total_processed} ({(total_statuses_applied/total_processed*100):.1f}%)")

            # Add manual secrets
            manual_secrets_start = datetime.now()
            added_manual_count = 0
            for manual_secret in manual_secrets:
                existing_manual = db_session.query(Secret).filter(
                    Secret.scan_id == scan_id,
                    Secret.secret == manual_secret.secret,
                    Secret.path == manual_secret.path,
                    Secret.line == manual_secret.line,
                    Secret.type == manual_secret.type
                ).first()
                
                if not existing_manual:
                    new_manual_secret = Secret(
                        scan_id=scan_id,
                        path=manual_secret.path,
                        line=manual_secret.line,
                        secret=manual_secret.secret,
                        hash_from_ci=build_hash_from_ci(
                            ci_project,
                            manual_secret.path or "",
                            manual_secret.secret or "",
                            manual_secret.line or 0,
                        ),
                        context=manual_secret.context,
                        severity=manual_secret.severity,
                        type=manual_secret.type,
                        status=manual_secret.status,
                        is_exception=manual_secret.is_exception,
                        exception_comment=manual_secret.exception_comment,
                        confirmed_by=manual_secret.confirmed_by,
                        refuted_by=manual_secret.refuted_by,
                        refuted_at=manual_secret.refuted_at
                    )
                    db_session.add(new_manual_secret)
                    added_manual_count += 1
            
            if added_manual_count > 0:
                db_session.commit()
                manual_secrets_time = (datetime.now() - manual_secrets_start).total_seconds()
                logger.info(f"📝 Добавлено {added_manual_count} ручных секретов за {manual_secrets_time:.2f} секунд")
            
            total_processing_time = (datetime.now() - start_time).total_seconds()
            update_scan_counters(db_session, scan_id)
            logger.info(f"🎊 Скан '{scan_id}' полностью обработан за {total_processing_time:.2f} секунд:")
            logger.info(f"   📊 Всего секретов: '{len(results)}'")
            #logger.info(f"   📝 Ручных секретов: {added_manual_count}")
            logger.info(f"   📂 Файлов просканировано: '{scan.files_scanned}'")
            logger.info(f"   📂 Файлов пропущено по правилам: '{scan.excluded_files_count}'")
            #logger.info(f"   🗺️ Применено предыдущих статусов: {len(previous_secrets_map)}")
            
            return

        logger.error(f"❓ Неизвестный статус получен для scan '{scan_id}': {data.get('Status')}")
        
    except Exception as e:
        logger.error(f"❌ Критическая ошибка при обработке результатов скана '{scan_id}': {type(e).__name__}: {e}")
        import traceback
        logger.error(f"📋 Traceback: {traceback.format_exc()}")
        
        # Попытаемся пометить скан как failed
        try:
            scan = db_session.query(Scan).filter(Scan.id == scan_id).first()
            if scan:
                scan.status = "failed"
                scan.completed_at = datetime.now()
                scan.error_message = f"Background processing error: {str(e)}"
                db_session.commit()
        except:
            pass

def update_scan_counters(db: Session, scan_id: str):
    try:
        """Update denormalized counters in scans table"""
        high_count = db.query(func.count(Secret.id)).filter(
            Secret.scan_id == scan_id,
            Secret.severity == "High",
            Secret.is_exception == False
        ).scalar() or 0
        
        potential_count = db.query(func.count(Secret.id)).filter(
            Secret.scan_id == scan_id,
            Secret.severity == "Potential", 
            Secret.is_exception == False
        ).scalar() or 0
        
        scan = db.query(Scan).filter(Scan.id == scan_id).first()
        if scan:
            scan.high_secrets_count = high_count
            scan.potential_secrets_count = potential_count
            db.commit()
    except Exception as error:
        logger.critical(f"Ошибка обновления счетчика секретов: {error}", exc_info=True)

def apply_secret_status(secret: Secret, status: str, comment: str, current_user: str, changed_at: datetime):
    """Apply a status decision to one secret record."""
    secret.status = status
    if status == "Refuted":
        secret.is_exception = True
        secret.exception_comment = comment
        secret.refuted_at = changed_at
        secret.refuted_by = current_user
        secret.confirmed_by = None
    elif status == "Confirmed":
        secret.is_exception = False
        secret.exception_comment = None
        secret.refuted_at = None
        secret.confirmed_by = current_user
        secret.refuted_by = None
    else:
        secret.is_exception = False
        secret.exception_comment = None
        secret.refuted_at = None
        secret.confirmed_by = None
        secret.refuted_by = None

def propagate_secret_status_to_newer_scans(
    db: Session,
    source_secret: Secret,
    status: str,
    comment: str,
    current_user: str,
    changed_at: datetime
) -> set:
    """Propagate a manual status decision to matching secrets in newer scans of the same project."""
    source_scan = db.query(Scan).filter(Scan.id == source_secret.scan_id).first()
    if not source_scan:
        return set()

    source_scan_date = source_scan.completed_at or source_scan.started_at
    if not source_scan_date:
        return set()

    matching_secrets_query = db.query(Secret).join(
        Scan, Secret.scan_id == Scan.id
    ).filter(
        Scan.project_name == source_scan.project_name,
        Scan.status == "completed",
        Scan.completed_at.is_not(None),
        Scan.completed_at > source_scan_date
    )

    if source_secret.hash_from_ci:
        matching_secrets_query = matching_secrets_query.filter(
            Secret.hash_from_ci == source_secret.hash_from_ci
        )
    else:
        matching_secrets_query = matching_secrets_query.filter(
            Secret.path == source_secret.path,
            Secret.line == source_secret.line,
            Secret.secret == source_secret.secret,
            Secret.type == source_secret.type
        )

    affected_scan_ids = set()
    for matching_secret in matching_secrets_query.all():
        apply_secret_status(matching_secret, status, comment, current_user, changed_at)
        affected_scan_ids.add(matching_secret.scan_id)

    affected_scan_ids |= propagate_refuted_to_other_entities(
        db, source_secret, source_scan, status, comment, current_user, changed_at
    )

    return affected_scan_ids


def propagate_refuted_to_other_entities(
    db: Session,
    source_secret: Secret,
    source_scan: Scan,
    status: str,
    comment: str,
    current_user: str,
    changed_at: datetime,
) -> set:
    """Make Refuted global: apply it to the same hash in the latest scan of every other entity.

    - Refuted: only secrets still without a decision ("No status") are updated;
      Confirmed/own Refuted decisions of other entities are left untouched.
    - Reset to "No status": only auto-refuted secrets pointing to this entity are reverted.
    - Confirmed is never propagated across entities.
    """
    if not source_secret.hash_from_ci or status not in ("Refuted", "No status"):
        return set()

    rows = (
        db.query(Secret, Scan.project_name, Scan.completed_at)
        .join(Scan, Secret.scan_id == Scan.id)
        .filter(
            Scan.project_name != source_scan.project_name,
            Scan.status == "completed",
            Scan.completed_at.isnot(None),
            Secret.hash_from_ci == source_secret.hash_from_ci,
        )
        .all()
    )

    latest_scan_by_entity = {}
    for secret, entity, completed_at in rows:
        current = latest_scan_by_entity.get(entity)
        if current is None or completed_at > current[0]:
            latest_scan_by_entity[entity] = (completed_at, secret.scan_id)

    auto_comment = build_auto_refuted_comment(source_scan.project_name, source_scan.id, comment)
    revert_prefix = f"{AUTO_REFUTED_PREFIX}{source_scan.project_name} / "

    affected_scan_ids = set()
    for secret, entity, _ in rows:
        if secret.scan_id != latest_scan_by_entity[entity][1]:
            continue
        if status == "Refuted":
            if secret.status not in (None, "No status"):
                continue
            apply_secret_status(secret, "Refuted", auto_comment, current_user, changed_at)
        else:
            if secret.status != "Refuted" or not (secret.exception_comment or "").startswith(revert_prefix):
                continue
            apply_secret_status(secret, "No status", "", current_user, changed_at)
        affected_scan_ids.add(secret.scan_id)

    return affected_scan_ids

async def run_results_background(handler, scan_id: str, data: dict):
    """Запускает фоновую обработку со своей сессией БД (сессия запроса к этому моменту уже закрыта)"""
    db = SessionLocal()
    try:
        await handler(scan_id, data, db)
    except Exception:
        db.rollback()
        logger.exception(f"❌ Ошибка фоновой обработки результатов scan '{scan_id}'")
    finally:
        db.close()

@router.post("/get_results/{project_name}/{scan_id}")
async def receive_scan_results(project_name: str, scan_id: str, request: Request, 
                              background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    start_time = datetime.now()
    logger.info(f"📥 Получен callback для scan_id: '{scan_id}', project: '{project_name}'")
    
    try:
        # Получаем raw данные
        try:
            raw_data = await request.json()
            logger.info(f"📊 Размер полученных данных: {len(str(raw_data))} символов")
        except Exception as e:
            logger.error(f"❌ Ошибка чтения JSON из request для scan '{scan_id}': {type(e).__name__}: {e}")
            return {"status": "error", "message": "Failed to parse JSON from request"}
        
        # Декомпрессируем если нужно
        try:
            data = decompress_callback_data(raw_data)
            logger.info(f"✅ Данные успешно декомпрессированы для scan '{scan_id}'")
        except ValueError as e:
            logger.error(f"❌ Ошибка декомпрессии для scan '{scan_id}': {e}")
            return {"status": "error", "message": "Data decompression failed"}
        except Exception as e:
            logger.error(f"❌ Неожиданная ошибка при декомпрессии для scan '{scan_id}': {type(e).__name__}: {e}")
            return {"status": "error", "message": "Unexpected decompression error"}
        
    except Exception as e:
        logger.error(f"❌ Критическая ошибка при получении данных для scan '{scan_id}': {type(e).__name__}: {e}")
        import traceback
        logger.error(f"📋 Traceback: {traceback.format_exc()}")
        return {"status": "error", "message": "Critical error processing request data"}

    # Быстрая проверка что скан существует
    try:
        scan = db.query(Scan).filter(Scan.id == scan_id).first()
        if not scan:
            logger.error(f"❌ Скан не найден в БД: '{scan_id}'")
            return {"status": "error", "message": "Scan not found"}
        logger.info(f"🔍 Текущий статус скана {scan_id}: {scan.status}")
    except Exception as e:
        logger.error(f"❌ Ошибка при поиске скана '{scan_id}' в БД: {type(e).__name__}: {e}")
        return {"status": "error", "message": "Database error while finding scan"}

    # Запускаем обработку в фоне
    try:
        if is_forbidden_callback(data, scan):
            background_tasks.add_task(run_results_background, process_forbidden_results_background, scan_id, data)
        else:
            background_tasks.add_task(run_results_background, process_scan_results_background, scan_id, data)
        
        processing_time = (datetime.now() - start_time).total_seconds()
        logger.info(f"⚡ Callback для scan '{scan_id}' принят и отправлен в фоновую обработку за {processing_time:.2f} секунд")
        
        return {"status": "accepted", "message": "Results received and queued for processing"}
    except Exception as e:
        logger.error(f"❌ Ошибка при добавлении задачи в фон для scan '{scan_id}': {type(e).__name__}: {e}")
        return {"status": "error", "message": "Failed to queue background processing"}

@router.get("/scan/{scan_id}/results", response_class=HTMLResponse)
async def scan_results(
    request: Request,
    scan_id: str,
    severity_filter: str = "",
    type_filter: str = "",
    show_exceptions: bool = False,
    current_user: str = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    try:
        # Обновляем денормализованные счетчики
        update_scan_counters(db, scan_id)

        scan = db.query(Scan).filter(Scan.id == scan_id).first()
        if not scan:
            raise HTTPException(status_code=404, detail="Scan not found")
        
        if normalize_scan_type(scan.scan_type) == "forbidden":
            return RedirectResponse(url=get_full_url(f"scan/{scan_id}/forbidden-results"), status_code=302)
        
        # Получаем проект
        project = db.query(Project).filter(Project.name == scan.project_name).first()

        # Денормализованные счетчики
        high_secrets = scan.high_secrets_count or 0
        potential_secrets = scan.potential_secrets_count or 0
        total_secrets = high_secrets + potential_secrets

        # Уникальные значения
        unique_types = [
            row[0] for row in db.query(Secret.type.distinct())
            .filter(Secret.scan_id == scan_id).all() if row[0]
        ]
        unique_severities = [
            row[0] for row in db.query(Secret.severity.distinct())
            .filter(Secret.scan_id == scan_id).all() if row[0]
        ]

        secrets_data = build_secrets_data_list(
            db, scan_id, include_previous_status=True, scan=scan, project_name=scan.project_name
        )

        return templates.TemplateResponse("scan_results.html", {
            "request": request,
            "scan": scan,
            "project": project,
            "secrets_data": secrets_data,
            "project_repo_url": project.repo_url or "",
            "scan_commit": scan.repo_commit or "",
            "unique_types": unique_types,
            "unique_severities": unique_severities,
            "total_secrets": total_secrets,
            "high_secrets": high_secrets,
            "potential_secrets": potential_secrets,
            "HUB_TYPE": HUB_TYPE,
            "current_filters": {
                "severity": severity_filter,
                "type": type_filter,
                "show_exceptions": show_exceptions
            },
            "current_user": current_user
        })

    except HTTPException:
        raise
    except Exception:
        logger.critical(
            f"Ошибка при отображении результатов скана scan_id='{scan_id}' пользователем '{current_user}'",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail="Internal server error")

@router.post("/secrets/{secret_id}/update-status")
async def update_secret_status(
    secret_id: int,
    status: str = Form(...),
    comment: str = Form(""),
    current_user: str = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    try:
        secret = db.query(Secret).filter(Secret.id == secret_id).first()
        if not secret:
            raise HTTPException(status_code=404, detail="Secret not found")
        
        changed_at = datetime.now()
        apply_secret_status(secret, status, comment, current_user, changed_at)
        affected_scan_ids = propagate_secret_status_to_newer_scans(
            db,
            secret,
            status,
            comment,
            current_user,
            changed_at
        )
        
        db.commit()
        
        # Обновляем денормализованные счетчики
        update_scan_counters(db, secret.scan_id)
        for affected_scan_id in affected_scan_ids:
            update_scan_counters(db, affected_scan_id)
        
        user_logger.info(
            f"User '{current_user}' updated secret status to '{status}' "
            f"for secret ID {secret_id}; propagated to {len(affected_scan_ids)} newer scans"
        )
        return {"status": "success"}
    
    except HTTPException:
        raise
    except Exception:
        logger.critical(
            f"Ошибка при обновлении статуса секрета (id={secret_id}, user='{current_user}')",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail="Internal server error")

@router.post("/secrets/bulk-action")
async def bulk_secret_action(
    request: Request,
    current_user: str = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    try:
        data = await request.json()
        raw_secret_ids = data.get("secret_ids", [])
        action = data.get("action")
        value = data.get("value", "")
        comment = data.get("comment", "") or ""
        scan_id = data.get("scan_id")

        # Строгая валидация: массовое изменение статуса необратимо по смыслу
        # (уходит в falses), поэтому любые сомнительные входные данные — отказ.
        if not isinstance(raw_secret_ids, list) or not raw_secret_ids:
            return JSONResponse(status_code=400, content={"status": "error", "message": "secret_ids must be a non-empty list"})
        try:
            secret_ids = list(dict.fromkeys(int(sid) for sid in raw_secret_ids))
        except (TypeError, ValueError):
            return JSONResponse(status_code=400, content={"status": "error", "message": "secret_ids must be integers"})

        allowed_values = {
            "status": {"Confirmed", "Refuted", "No status"},
            "severity": {"High", "Potential"},
        }
        if action not in allowed_values or value not in allowed_values[action]:
            return JSONResponse(status_code=400, content={"status": "error", "message": "Invalid action or value"})

        secrets = db.query(Secret).filter(Secret.id.in_(secret_ids)).all()

        if len(secrets) != len(secret_ids):
            found_ids = {s.id for s in secrets}
            missing = [sid for sid in secret_ids if sid not in found_ids]
            logger.warning(f"Bulk action by '{current_user}' rejected: unknown secret ids {missing[:20]}")
            return JSONResponse(status_code=400, content={"status": "error", "message": "Some secrets were not found"})

        if scan_id:
            foreign = [s.id for s in secrets if s.scan_id != scan_id]
            if foreign:
                logger.warning(
                    f"Bulk action by '{current_user}' rejected: secrets {foreign[:20]} do not belong to scan '{scan_id}'"
                )
                return JSONResponse(status_code=400, content={"status": "error", "message": "Secrets do not belong to this scan"})
        affected_scan_ids = set()
        changed_at = datetime.now()
        
        for secret in secrets:
            affected_scan_ids.add(secret.scan_id)
            
            if action == "status":
                apply_secret_status(secret, value, comment, current_user, changed_at)
                affected_scan_ids.update(
                    propagate_secret_status_to_newer_scans(
                        db,
                        secret,
                        value,
                        comment,
                        current_user,
                        changed_at
                    )
                )
            elif action == "severity":
                secret.severity = value
        
        db.commit()
        
        # Обновляем счетчики для всех затронутых сканов
        for scan_id in affected_scan_ids:
            update_scan_counters(db, scan_id)
        
        user_logger.info(
            f"User '{current_user}' performed bulk action '{action}' "
            f"on {len(secret_ids)} secrets (value: '{value}', scan: '{scan_id}', ids: {secret_ids})"
        )
        return {"status": "success"}
    
    except HTTPException:
        raise
    except Exception as e:
        logger.critical(
            f"Ошибка при массовом изменении секретов пользователем '{current_user}' "
            f"(action={action}, ids={len(secret_ids)})",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail="Internal server error")

@router.post("/secrets/add-custom")
async def add_custom_secret(request: Request, scan_id: str = Form(...), secret_value: str = Form(...),
                           context: str = Form(...), line: int = Form(...), secret_type: str = Form(...),
                           file_path: str = Form(...), lightweight: str = Form("false"),
                           current_user: str = Depends(get_current_user), 
                           db: Session = Depends(get_db)):
    """Add a custom secret found by user"""
    try:
        logger.info(f"Attempting to add custom secret for scan_id: '{scan_id}'")
        
        scan = db.query(Scan).filter(Scan.id == scan_id).first()
        if not scan:
            logger.error(f"Scan not found in database: '{scan_id}'")
            return JSONResponse(status_code=404, content={"status": "error", "message": f"Scan not found: {scan_id}"})
        
        project = db.query(Project).filter(Project.name == scan.project_name).first()
        if not project:
            logger.error(f"Project not found: '{scan.project_name}'")
            return JSONResponse(status_code=404, content={"status": "error", "message": "Project not found"})
        
        normalized_path = normalize_file_path(file_path, project.repo_url)
        
        modified_secret_value = secret_value + MANUAL_SECRET_SUFFIX
        
        manual_context_info = "\nДанный секрет был добавлен вручную. Перед выставлением замечаний - перепроверьте существует ли данный секрет в текущей версии кода. \nЕсли данного секрета больше не существует - вы можете удалить эту запись по кнопке снизу"
        full_context = context + manual_context_info
        
        existing_secret = db.query(Secret).filter(
            Secret.scan_id == scan_id,
            Secret.path == normalized_path,
            Secret.line == line,
            Secret.secret == modified_secret_value
        ).first()
        
        if existing_secret:
            return JSONResponse(status_code=400, content={"status": "error", "message": "Secret already exists"})
        
        new_secret = Secret(
            scan_id=scan_id,
            path=normalized_path,
            line=line,
            secret=modified_secret_value,
            hash_from_ci=build_hash_from_ci(
                get_ci_project_name(db, scan.project_name),
                normalized_path or "",
                modified_secret_value or "",
                line or 0,
            ),
            context=full_context,
            severity="High",
            confidence=1.0,
            type=secret_type,
            status="Confirmed",
            is_exception=False,
            confirmed_by=current_user
        )
        
        db.add(new_secret)
        db.commit()
        
        # Обновляем денормализованные счетчики
        update_scan_counters(db, scan_id)
        user_logger.info(f"User '{current_user}' added custom secret to scan '{scan_id}' in project '{scan.project_name}'")
        
        #logger.info(f"Custom secret successfully added with ID: '{new_secret.id}'")

        added_secret = build_secret_dict(new_secret)
        use_lightweight = str(lightweight).lower() in ("1", "true", "yes")

        if use_lightweight:
            logger.info(f"Custom secret added by '{current_user}' to scan '{scan_id}' (lightweight)")
            return JSONResponse(
                status_code=200,
                content={
                    "status": "success",
                    "message": "Secret added successfully",
                    "added_secret": added_secret,
                }
            )

        # Get updated secrets data (full refresh for backward compatibility)
        secrets_data = build_secrets_data_list(db, scan_id)

        logger.info(f"Custom secret added by '{current_user}' to scan '{scan_id}'")
        return JSONResponse(
            status_code=200,
            content={
                "status": "success", 
                "message": "Secret added successfully",
                "added_secret": added_secret,
                "secrets_data": secrets_data
            }
        )
        
    except Exception as e:
        logger.error(f"Error adding custom secret: {e}")
        import traceback
        logger.error(f"Traceback: {traceback.format_exc()}")
        return JSONResponse(status_code=500, content={"status": "error", "message": f"Failed to add secret: {str(e)}"})

@router.post("/secrets/{secret_id}/delete")
async def delete_secret(secret_id: int, current_user: str = Depends(get_current_user), db: Session = Depends(get_db)):
    """Delete a secret from database"""
    try:
        secret = db.query(Secret).filter(Secret.id == secret_id).first()
        if not secret:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Secret not found"})
        
        scan_id = secret.scan_id
        db.delete(secret)
        db.commit()
        
        # Обновляем денормализованные счетчики
        update_scan_counters(db, scan_id)
        
        # Get updated secrets data
        secrets_data = build_secrets_data_list(db, scan_id)
        
        logger.warning(f"Secret '{secret_id}' deleted by '{current_user}'")
        return {
            "status": "success",
            "message": "Secret deleted successfully", 
            "secrets_data": secrets_data
        }
        
    except Exception as e:
        logger.error(f"Error deleting secret: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to delete secret"})

@router.post("/scan/{scan_id}/delete")
async def delete_scan(
    scan_id: str,
    current_user: str = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    try:
        scan = db.query(Scan).filter(Scan.id == scan_id).first()
        if not scan:
            raise HTTPException(status_code=404, detail="Scan not found")
        
        project_name = scan.project_name
        
        # Удаляем все секреты и исключения, связанные с этим сканом
        db.query(Secret).filter(Secret.scan_id == scan_id).delete()
        db.query(ForbiddenViolation).filter(ForbiddenViolation.scan_id == scan_id).delete()
        
        # Удаляем сам скан
        db.delete(scan)
        db.commit()
        
        user_logger.warning(
            f"User '{current_user}' deleted scan '{scan_id}' from project '{project_name}'"
        )
        
        return RedirectResponse(
            url=get_full_url(f"project/{project_name}?success=scan_deleted"),
            status_code=302
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.critical(
            f"Ошибка при удалении скана scan_id '{scan_id}'",
            exc_info=True
        )
        raise HTTPException(status_code=500, detail="Internal server error")

@router.get("/scan/{scan_id}/forbidden-results", response_class=HTMLResponse)
async def forbidden_scan_results(
    request: Request,
    scan_id: str,
    current_user: str = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        update_forbidden_scan_counters(db, scan_id)
        scan = db.query(Scan).filter(Scan.id == scan_id).first()
        if not scan:
            raise HTTPException(status_code=404, detail="Scan not found")

        if normalize_scan_type(scan.scan_type) != "forbidden":
            return RedirectResponse(url=get_full_url(f"scan/{scan_id}/results"), status_code=302)

        project = db.query(Project).filter(Project.name == scan.project_name).first()
        violations_query = db.query(ForbiddenViolation).filter(
            ForbiddenViolation.scan_id == scan_id
        ).order_by(ForbiddenViolation.path).all()

        forbidden_summary = {}
        if scan.forbidden_summary:
            try:
                forbidden_summary = json.loads(scan.forbidden_summary)
            except json.JSONDecodeError:
                forbidden_summary = {}

        violations_data = []
        for violation in violations_query:
            reasons = []
            if violation.violation_reasons:
                try:
                    reasons = json.loads(violation.violation_reasons)
                except json.JSONDecodeError:
                    reasons = [violation.violation_reasons]

            violations_data.append({
                "id": violation.id,
                "path": html.escape(violation.path or "", quote=True),
                "size": violation.size or 0,
                "category": html.escape(violation.category or "", quote=True),
                "language": html.escape(violation.language or "", quote=True),
                "extension": html.escape(violation.extension or "", quote=True),
                "is_binary": bool(violation.is_binary),
                "binary_reason": html.escape(violation.binary_reason or "", quote=True),
                "is_blocking": bool(violation.is_blocking),
                "violation_reasons": [html.escape(str(r), quote=True) for r in reasons],
                "status": html.escape(violation.status or "No status", quote=True),
                "is_exception": bool(violation.is_exception),
                "exception_comment": html.escape(violation.exception_comment or "", quote=True),
                "hash_from_ci": violation.hash_from_ci or "",
            })

        return templates.TemplateResponse("forbidden_results.html", {
            "request": request,
            "scan": scan,
            "project": project,
            "violations_data": violations_data,
            "forbidden_summary": forbidden_summary,
            "violations_count": scan.violations_count or 0,
            "HUB_TYPE": HUB_TYPE,
            "current_user": current_user,
        })
    except HTTPException:
        raise
    except Exception:
        logger.critical("Error rendering forbidden results for %s", scan_id, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


def _trigger_forbidden_falses_refresh():
    try:
        from services.forbidden_falses_export_service import refresh_forbidden_falses_file
        refresh_forbidden_falses_file()
    except Exception as e:
        logger.error("Failed to refresh forbidden falses.txt: %s", e)


@router.post("/forbidden-violations/{violation_id}/update-status")
async def update_violation_status(
    violation_id: int,
    status: str = Form(...),
    comment: str = Form(""),
    current_user: str = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        violation = db.query(ForbiddenViolation).filter(ForbiddenViolation.id == violation_id).first()
        if not violation:
            raise HTTPException(status_code=404, detail="Violation not found")

        changed_at = datetime.now()
        apply_violation_status(violation, status, comment, current_user, changed_at)
        affected_scan_ids = propagate_violation_status_to_newer_scans(
            db, violation, status, comment, current_user, changed_at
        )
        db.commit()

        update_forbidden_scan_counters(db, violation.scan_id)
        for affected_scan_id in affected_scan_ids:
            update_forbidden_scan_counters(db, affected_scan_id)

        if status == "Refuted":
            _trigger_forbidden_falses_refresh()

        return {"status": "success"}
    except HTTPException:
        raise
    except Exception:
        logger.critical("Error updating violation status id=%s", violation_id, exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/forbidden-violations/bulk-action")
async def bulk_violation_action(
    request: Request,
    current_user: str = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        data = await request.json()
        violation_ids = data.get("violation_ids", [])
        action = data.get("action")
        value = data.get("value", "")
        comment = data.get("comment", "")

        if not violation_ids or not action:
            return JSONResponse(status_code=400, content={"status": "error", "message": "Invalid request"})

        affected_scan_ids = set()
        refuted_any = False
        changed_at = datetime.now()

        for violation_id in violation_ids:
            violation = db.query(ForbiddenViolation).filter(ForbiddenViolation.id == violation_id).first()
            if not violation:
                continue

            if action == "status":
                apply_violation_status(violation, value, comment, current_user, changed_at)
                propagated = propagate_violation_status_to_newer_scans(
                    db, violation, value, comment, current_user, changed_at
                )
                affected_scan_ids.update(propagated)
                affected_scan_ids.add(violation.scan_id)
                if value == "Refuted":
                    refuted_any = True

        db.commit()
        for scan_id in affected_scan_ids:
            update_forbidden_scan_counters(db, scan_id)

        if refuted_any:
            _trigger_forbidden_falses_refresh()

        return {"status": "success", "updated": len(violation_ids)}
    except Exception:
        logger.critical("Bulk violation action failed", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/scan/{scan_id}/export")
async def export_scan_results(
    scan_id: str,
    status_filter: List[str] = Query(default=[]),
    severity_filter: List[str] = Query(default=[]),
    type_filter: List[str] = Query(default=[]),
    search: str = Query(default=""),
    current_user: str = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    try:
        scan = db.query(Scan).filter(Scan.id == scan_id).first()
        if not scan:
            raise HTTPException(status_code=404, detail="Scan not found")

        commit_short = scan.repo_commit[:7] if scan.repo_commit else "unknown"

        if normalize_scan_type(scan.scan_type) == "forbidden":
            violations = db.query(ForbiddenViolation).filter(
                ForbiddenViolation.scan_id == scan_id,
                ForbiddenViolation.is_exception == False,
            ).order_by(ForbiddenViolation.path).all()

            export_data = []
            for violation in violations:
                reasons = []
                if violation.violation_reasons:
                    try:
                        reasons = json.loads(violation.violation_reasons)
                    except json.JSONDecodeError:
                        reasons = [violation.violation_reasons]

                export_data.append({
                    "path": violation.path,
                    "extension": violation.extension,
                    "category": violation.category,
                    "language": violation.language,
                    "is_blocking": bool(violation.is_blocking),
                    "violation_reasons": reasons,
                })

            filename = f"{scan.project_name}_{commit_short}_forbidden.json"
            formatted_json = json.dumps(export_data, indent=2, ensure_ascii=False)
            user_logger.info(f"Forbidden results for '{scan_id}' exported by user '{current_user}' (JSON)")
            return Response(
                content=formatted_json,
                media_type="application/json; charset=utf-8",
                headers={"Content-Disposition": attachment_content_disposition(filename)},
            )

        secrets = get_secrets_for_export(
            db,
            scan_id,
            status_filters=status_filter,
            severity_filters=severity_filter,
            type_filters=type_filter,
            search=search,
        )

        ci_project = get_ci_project_name(db, scan.project_name)
        project = db.query(Project).filter(Project.name == scan.project_name).first()
        export_data = {
            "scan": build_scan_export_info(scan, project),
            "secrets": [build_secret_export_item(secret, ci_project) for secret in secrets],
        }

        # Generate filename
        filename = f"{scan.project_name}_{commit_short}.json"

        # Генерируем отформатированный JSON
        formatted_json = json.dumps(export_data, indent=2, ensure_ascii=False)
        user_logger.info(f"Results for '{scan_id}' exported by user '{current_user}' (JSON)")

        return Response(
            content=formatted_json,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": attachment_content_disposition(filename)}
        )

    except HTTPException:
        raise  # пробрасываем дальше, чтобы FastAPI сам обработал
    except Exception as e:
        logger.critical(f"Ошибка при экспорте результатов для scan_id '{scan_id}'")
        raise HTTPException(status_code=500, detail="Internal server error")

@router.get("/scan/{scan_id}/export-html")
async def export_scan_results_html(
    scan_id: str,
    status_filter: List[str] = Query(default=[]),
    severity_filter: List[str] = Query(default=[]),
    type_filter: List[str] = Query(default=[]),
    search: str = Query(default=""),
    current_user: str = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    try:
        scan = db.query(Scan).filter(Scan.id == scan_id).first()
        if not scan:
            raise HTTPException(status_code=404, detail="Scan not found")
        
        project = db.query(Project).filter(Project.name == scan.project_name).first()
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")

        commit_short = scan.repo_commit[:7] if scan.repo_commit else "unknown"

        if normalize_scan_type(scan.scan_type) == "forbidden":
            violations_count = db.query(func.count(ForbiddenViolation.id)).filter(
                ForbiddenViolation.scan_id == scan_id,
                ForbiddenViolation.is_exception == False,
            ).scalar() or 0

            if violations_count > HTML_REPORT_MAX_ITEMS:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Cannot generate HTML report: too many violations ({violations_count}). "
                        f"Maximum allowed: {HTML_REPORT_MAX_ITEMS}. Please use JSON export instead."
                    ),
                )

            violations = db.query(ForbiddenViolation).filter(
                ForbiddenViolation.scan_id == scan_id,
                ForbiddenViolation.is_exception == False,
            ).order_by(ForbiddenViolation.category, ForbiddenViolation.path).all()

            html_content = await asyncio.to_thread(
                generate_forbidden_html_report, scan, project, violations, HUB_TYPE
            )
            filename = f"{scan.project_name}_{commit_short}_forbidden.html"
            user_logger.info(f"Forbidden results for '{scan_id}' exported by user '{current_user}' (HTML)")
            return HTMLResponse(
                content=html_content,
                headers={"Content-Disposition": attachment_content_disposition(filename)},
            )
        
        # Подсчитать количество секретов перед их загрузкой
        secrets = get_secrets_for_export(
            db,
            scan_id,
            status_filters=status_filter,
            severity_filters=severity_filter,
            type_filters=type_filter,
            search=search,
        )
        secrets_count = len(secrets)
        
        # Проверить лимит
        if secrets_count > HTML_REPORT_MAX_ITEMS:
            raise HTTPException(
                status_code=400, 
                detail=f"Cannot generate HTML report: too many secrets ({secrets_count}). "
                       f"Maximum allowed: {HTML_REPORT_MAX_ITEMS}. Please use JSON export instead."
            )
        
        # Выполнить генерацию отчета в отдельном потоке
        refuted_secrets, refuted_total = get_refuted_secrets_for_report(
            db,
            scan_id,
            status_filters=status_filter,
            severity_filters=severity_filter,
            type_filters=type_filter,
            search=search,
        )

        html_content = await asyncio.to_thread(
            generate_html_report, scan, project, secrets, HUB_TYPE, refuted_secrets, refuted_total,
            get_refutation_origins(db, scan, list(secrets) + list(refuted_secrets)),
        )
        
        filename = f"{scan.project_name}_{commit_short}.html"
        user_logger.info(f"Results for '{scan_id}' exported by user '{current_user}' (HTML)")
        
        return HTMLResponse(
            content=html_content,
            headers={"Content-Disposition": attachment_content_disposition(filename)}
        )

    except HTTPException:
        raise  # пробрасываем дальше, чтобы FastAPI сам вернул нужный статус
    except Exception as e:
        logger.critical(f"Ошибка при экспорте HTML для scan_id '{scan_id}'")
        raise HTTPException(status_code=500, detail="Internal server error")