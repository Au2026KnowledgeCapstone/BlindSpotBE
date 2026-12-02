"""Project-owned discovery lifecycle and revision-safe map persistence."""
import base64
import hashlib
import json
from datetime import datetime, timezone
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ServiceError
from app.models import Environment, EnvironmentDiscovery, DiscoveryEvidence
from app.schemas.discoveries import DiscoveryCreate
from app.services import capability_client
from app.services.object_store import store_for
from app.services.resources import credential_cipher, scoped, uid


TERMINAL = {"finished", "failed", "cancelled", "interrupted", "stale"}


def now():
    return datetime.now(timezone.utc)


def _origin(url):
    parsed = urlsplit(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    default = 443 if parsed.scheme == "https" else 80
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname.lower().rstrip(".")
    return f"{parsed.scheme}://{host}" + (f":{port}" if port != default else "")


def _evidence_out(db, row, pid, eid):
    records = db.scalars(select(DiscoveryEvidence).where(
        DiscoveryEvidence.environment_discovery_id == row.id,
    ).order_by(DiscoveryEvidence.created_at, DiscoveryEvidence.id)).all()
    return [{
        "id": str(item.id), "media_type": item.media_type, "sha256": item.sha256,
        "step_index": item.step_index,
        "url": f"/projects/{pid}/environments/{eid}/discoveries/{row.id}/evidence/{item.id}",
    } for item in records]


def out(db, row):
    return {
        "id": str(row.id), "project_id": str(row.project_id), "environment_id": str(row.environment_id),
        "revision": row.revision, "status": row.status, "progress": row.progress or {},
        "usage": row.usage or {},
        "application_map": row.application_map if row.status == "finished" else None,
        "evidence": _evidence_out(db, row, row.project_id, row.environment_id),
        "error": row.error, "created_at": row.created_at, "completed_at": row.completed_at,
    }


async def start(db: Session, context, environment_id, request, options: DiscoveryCreate):
    environment = scoped(db, Environment, context.project_id, environment_id, lock=True)
    credentials = {}
    if environment.encrypted_credentials:
        try:
            credentials = json.loads(credential_cipher().decrypt(environment.encrypted_credentials.encode()))
        except ServiceError:
            raise
        except Exception:
            raise ServiceError("credentials_unavailable", "Environment credentials could not be decrypted.", 503) from None

    identifier = uuid4()
    discovery = EnvironmentDiscovery(
        id=identifier, project_id=uid(context.project_id), environment_id=environment.id,
        revision=environment.revision, request_id=str(identifier), status="queued",
        progress={"actions_completed": 0, "states_discovered": 0, "queue_remaining": 0, "steps": []},
    )
    db.add(discovery)
    db.commit()
    payload = {
        "request_id": str(identifier), "environment_id": str(environment.id),
        "revision": environment.revision, "target_url": environment.base_url,
        "credentials": credentials, **options.model_dump(mode="json"),
    }
    db.rollback()
    try:
        accepted = await capability_client.discovery_request(
            request, "POST", "/v1/discoveries", payload, expected_status=202,
        )
        if accepted.get("discovery_id") != str(identifier) or accepted.get("status") not in {"queued", "running"}:
            raise ServiceError("invalid_ai_response", "AIS returned an invalid discovery acknowledgment.", 502)
    except ServiceError:
        row = db.get(EnvironmentDiscovery, identifier)
        if row:
            row.status, row.error, row.completed_at = "failed", "discovery_start_failed", now()
            db.commit()
        raise
    row = db.get(EnvironmentDiscovery, identifier)
    row.status = accepted["status"]
    db.commit()
    return out(db, row)


async def get(db: Session, context, environment_id, discovery_id, request):
    row = db.scalar(select(EnvironmentDiscovery).where(
        EnvironmentDiscovery.id == uid(discovery_id),
        EnvironmentDiscovery.project_id == uid(context.project_id),
        EnvironmentDiscovery.environment_id == uid(environment_id),
    ))
    if row is None:
        raise ServiceError("not_found", "Discovery not found.", 404)
    environment = scoped(db, Environment, context.project_id, environment_id)
    if environment.revision != row.revision:
        should_cancel = row.status not in TERMINAL
        request_id = row.request_id
        row.status, row.error, row.completed_at = "stale", "environment_revision_changed", now()
        db.commit()
        if should_cancel:
            try:
                await capability_client.discovery_request(request, "POST", f"/v1/discoveries/{request_id}/cancel")
            except ServiceError:
                pass
        return out(db, row)
    if row.status in TERMINAL:
        return out(db, row)
    request_id, revision = row.request_id, row.revision
    db.rollback()
    status = await capability_client.discovery_request(request, "GET", f"/v1/discoveries/{request_id}")
    if status.get("discovery_id") != request_id or status.get("environment_id") != str(environment.id) or status.get("revision") != revision:
        raise ServiceError("invalid_ai_response", "AIS discovery status does not match this environment revision.", 502)
    if status.get("status") not in {"queued", "running", "finished", "failed", "cancelled", "interrupted"}:
        raise ServiceError("invalid_ai_response", "AIS returned an unknown discovery status.", 502)

    current_environment = scoped(db, Environment, context.project_id, environment_id)
    if current_environment.revision != revision:
        db.rollback()
        row = db.get(EnvironmentDiscovery, uid(discovery_id))
        row.status, row.error, row.completed_at = "stale", "environment_revision_changed", now()
        db.commit()
        if status["status"] not in {"finished", "failed", "cancelled", "interrupted"}:
            try:
                await capability_client.discovery_request(request, "POST", f"/v1/discoveries/{request_id}/cancel")
            except ServiceError:
                pass
        return out(db, row)

    row = db.scalar(select(EnvironmentDiscovery).where(
        EnvironmentDiscovery.id == uid(discovery_id),
    ).with_for_update())
    if row.status in TERMINAL:
        db.rollback()
        return out(db, row)
    row.status = status["status"]
    row.progress = status.get("progress") or {}
    row.usage = status.get("usage") or {}
    row.error = status.get("error")
    stored = []
    evidence_store = None
    if row.status == "finished":
        result = status.get("result")
        if not isinstance(result, dict) or result.get("request_id") != request_id or result.get("environment_id") != str(environment.id) or result.get("revision") != revision:
            raise ServiceError("invalid_ai_response", "AIS returned a discovery result for a different environment revision.", 502)
        application_map = result.get("application_map")
        if not isinstance(application_map, dict) or application_map.get("version") != "scoped-discovery-v3":
            raise ServiceError("invalid_ai_response", "AIS returned an invalid application map.", 502)
        if application_map.get("environment_id") != str(environment.id) or application_map.get("revision") != revision or application_map.get("target_origin") != _origin(environment.base_url):
            raise ServiceError("invalid_ai_response", "AIS application map does not match this environment revision.", 502)
        if len(json.dumps(application_map, separators=(",", ":"), ensure_ascii=False).encode()) > 512_000:
            raise ServiceError("invalid_ai_response", "AIS application map exceeds the storage limit.", 502)

        evidence_items = result.get("evidence") or []
        evidence_store = store_for("evidence")
        try:
            source_to_id = {}
            for item in evidence_items:
                if not isinstance(item, dict) or item.get("media_type") != "image/jpeg":
                    continue
                source_id = item.get("evidence_id", "")
                encoded = item.get("content_base64", "")
                if not isinstance(encoded, str):
                    raise ValueError("Invalid screenshot payload")
                data = base64.b64decode(encoded, validate=True)
                digest = hashlib.sha256(data).hexdigest()
                if source_id != "discovery:" + digest or len(data) > 1_500_000:
                    raise ValueError("Screenshot integrity check failed")
                if source_id in source_to_id:
                    continue
                storage_key = evidence_store.put(data, metadata={"project_id": str(row.project_id), "discovery_id": request_id, "sha256": digest})
                stored.append(storage_key)
                evidence_id = uuid4()
                source_to_id[source_id] = str(evidence_id)
                db.add(DiscoveryEvidence(
                    id=evidence_id, environment_discovery_id=row.id, project_id=row.project_id,
                    environment_id=row.environment_id, storage_key=storage_key,
                    media_type="image/jpeg", sha256=digest, step_index=item.get("step_index"),
                ))
            for state in application_map.get("states", []):
                source_id = state.get("screenshot_key")
                if source_id in source_to_id:
                    state["screenshot_key"] = source_to_id[source_id]
                    state["screenshot_url"] = f"/projects/{row.project_id}/environments/{row.environment_id}/discoveries/{row.id}/evidence/{source_to_id[source_id]}"
                else:
                    state["screenshot_key"] = None
                    state["screenshot_captured"] = False
            row.application_map = application_map
        except Exception as exc:
            db.rollback()
            for key in stored:
                try:
                    evidence_store.remove(key)
                except Exception:
                    pass
            if isinstance(exc, ServiceError):
                raise
            raise ServiceError("invalid_ai_response", "AIS returned invalid or unavailable discovery evidence.", 502) from None
        row.completed_at = now()
    elif row.status in {"failed", "cancelled", "interrupted"}:
        row.completed_at = now()
    try:
        db.commit()
    except Exception:
        db.rollback()
        if evidence_store is not None:
            for key in stored:
                try:
                    evidence_store.remove(key)
                except Exception:
                    pass
        raise ServiceError("discovery_storage_unavailable", "The discovery result could not be saved.", 503) from None
    return out(db, row)


async def cancel(db: Session, context, environment_id, discovery_id, request):
    row = db.scalar(select(EnvironmentDiscovery).where(
        EnvironmentDiscovery.id == uid(discovery_id),
        EnvironmentDiscovery.project_id == uid(context.project_id),
        EnvironmentDiscovery.environment_id == uid(environment_id),
    ).with_for_update())
    if row is None:
        raise ServiceError("not_found", "Discovery not found.", 404)
    if row.status not in TERMINAL:
        request_id = row.request_id
        db.rollback()
        response = await capability_client.discovery_request(request, "POST", f"/v1/discoveries/{request_id}/cancel")
        row = db.get(EnvironmentDiscovery, uid(discovery_id))
        row.status = response.get("status", "cancelled")
        if row.status not in TERMINAL:
            raise ServiceError("invalid_ai_response", "AIS returned an invalid cancellation status.", 502)
        row.error = "cancelled_by_user" if row.status == "cancelled" else row.error
        row.completed_at = now()
        db.commit()
    return out(db, row)


def get_evidence(db, context, environment_id, discovery_id, evidence_id):
    evidence = db.scalar(select(DiscoveryEvidence).where(
        DiscoveryEvidence.id == uid(evidence_id),
        DiscoveryEvidence.environment_discovery_id == uid(discovery_id),
        DiscoveryEvidence.project_id == uid(context.project_id),
        DiscoveryEvidence.environment_id == uid(environment_id),
    ))
    if evidence is None:
        raise ServiceError("not_found", "Discovery evidence not found.", 404)
    data = store_for("evidence").read(evidence.storage_key, evidence.sha256)
    return data, evidence.media_type
