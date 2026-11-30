"""
Exports and reports API (Phase 13), under /v1/reports.

  GET  /v1/reports/attack-navigator         the tenant's coverage as an ATT&CK Navigator layer (security:read)
  GET  /v1/reports/soc?days=30&format=json|csv|pdf   the security operations report (security:read)
  GET  /v1/reports/schedules                scheduled reports
  POST /v1/reports/schedules                {name, every: daily|weekly|monthly, hour, format: pdf|csv,
                                             integration_id (email), recipients} (settings:write)
  PUT  /v1/reports/schedules/{id}, DELETE /v1/reports/schedules/{id}
  POST /v1/reports/schedules/{id}/send      send it now
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from error_handling import internal_error
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from tenant_dependencies import MiddlewareTenant

import reports

router = APIRouter(prefix="/v1/reports", tags=["reports"])
logger = logging.getLogger(__name__)
TICK_SECONDS = int(os.getenv("LOGFORGE_REPORT_TICK_SECONDS", "600"))
CONTENT = {"pdf": "application/pdf", "csv": "text/csv"}


class ScheduleBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    every: str = Field("weekly", pattern="^(daily|weekly|monthly)$")
    hour: int = Field(7, ge=0, le=23)
    format: str = Field("pdf", pattern="^(pdf|csv)$")
    integration_id: str
    recipients: List[str] = Field(default_factory=list, max_length=50)
    enabled: bool = True


def _client():
    from dependencies import get_clickhouse_client

    return get_clickhouse_client()


async def _coverage(tenant_id: str) -> Dict[str, Any]:
    from routers.security_api import get_security_service

    return await get_security_service().get_mitre_coverage(tenant_id)


async def gather(tenant_id: str, start: datetime, end: datetime) -> Dict[str, Any]:
    """Everything the report needs, for one tenant and period."""
    from playbooks.store import PlaybookStore
    from services.case_service import CaseService
    from tier_manager import TierManager

    import storage_tiers as st

    client = _client()
    days = max(1, (end - start).days)
    alerts = await asyncio.to_thread(lambda: dict(client.query(
        "SELECT severity, count() FROM security_events_mt WHERE customer_id = {tenant:String} "
        "AND created_at >= {start:DateTime64(3)} AND created_at < {end:DateTime64(3)} GROUP BY severity",
        parameters={"tenant": tenant_id, "start": start, "end": end}).result_rows))
    case_metrics = await CaseService().metrics(tenant_id, days)
    try:
        coverage = await _coverage(tenant_id)
    except Exception as e:
        logger.warning("Report without coverage: %s", e)
        coverage = {}
    policies = await asyncio.to_thread(lambda: TierManager(client, None, st.load_config()).policies(tenant_id))
    runs = [r for r in await asyncio.to_thread(PlaybookStore(client).list_runs, tenant_id, None, 1000)
            if start.isoformat() <= r.created_at < end.isoformat()]
    approvals = [s["decision"] for r in runs for s in r.steps if s.get("decision")]
    return {"tenant": tenant_id, "start": start, "end": end, "alerts_by_severity": alerts,
            "case_metrics": case_metrics, "coverage": coverage,
            "retention": [p.__dict__ for p in policies.values()],
            "playbook_runs": [{"status": r.status} for r in runs], "approvals": approvals}


def _rows(client, sql: str, params: Dict[str, Any]) -> List[Dict[str, Any]]:
    result = client.query(sql, parameters=params)
    return [dict(zip(result.column_names, r)) for r in result.result_rows]


def _compliance_records(tenant_id: str, start: datetime, end: datetime) -> Dict[str, Any]:
    """The access review, keys, audit summary and holds, newest version of each row."""
    client = _client()
    p = {"tenant": tenant_id, "start": start, "end": end}
    users = _rows(client, """
        SELECT u.id AS id, u.email AS email, r.state AS status, r.granted AS roles, u.last_login_at AS last_login_at
        FROM (SELECT user_id, groupArrayIf(role, status = 'active') AS granted,
                     if(countIf(status = 'active') > 0, 'active', 'inactive') AS state
              FROM user_tenant_roles_mt WHERE tenant_id = {tenant:String} GROUP BY user_id) AS r
        INNER JOIN (SELECT id, argMax(email, updated_at) AS email, max(last_login_at) AS last_login_at
                    FROM users_mt GROUP BY id) AS u ON u.id = r.user_id
        WHERE NOT endsWith(u.email, '.system')""", p)  # API keys' service accounts: in the key section
    ids = [u["id"] for u in users]
    mfa = {r["user_id"] for r in _rows(client, "SELECT user_id FROM user_mfa_mt FINAL "
                                       "WHERE confirmed = 1 AND deleted = 0 AND user_id IN {ids:Array(String)}",
                                       {"ids": ids})} if ids else set()
    custom: Dict[str, List[str]] = {}
    for r in _rows(client, """
            SELECT m.user_id AS user_id, r.name AS name FROM custom_role_members_mt AS m FINAL
            INNER JOIN (SELECT id, name FROM custom_roles_mt FINAL WHERE customer_id = {tenant:String} AND deleted = 0) AS r
              ON r.id = m.role_id WHERE m.customer_id = {tenant:String} AND m.deleted = 0""", p):
        custom.setdefault(r["user_id"], []).append(r["name"])
    for u in users:
        u["mfa"] = u["id"] in mfa
        u["custom_roles"] = sorted(custom.get(u["id"], []))
    keys = _rows(client, """
        SELECT argMax(name, updated_at) AS name, argMax(created_by, updated_at) AS created_by,
               argMax(permissions, updated_at) AS permissions, max(last_used) AS last_used,
               argMax(expires_at, updated_at) AS expires_at, argMax(is_active, updated_at) AS is_active
        FROM api_keys_enterprise_mt WHERE customer_id = {tenant:String} GROUP BY id ORDER BY name""", p)
    creators = list({k["created_by"] for k in keys if k.get("created_by")})
    if creators:
        emails = {r["id"]: r["email"] for r in _rows(client, "SELECT id, argMax(email, updated_at) AS email "
                                                     "FROM users_mt WHERE id IN {ids:Array(String)} GROUP BY id",
                                                     {"ids": creators})}
        for k in keys:
            k["created_by"] = emails.get(k.get("created_by"), k.get("created_by", ""))
    audit = _rows(client, """
        SELECT action_type, resource_type, count() AS count FROM enterprise_audit_logs_mt
        WHERE tenant_id = {tenant:String} AND timestamp >= {start:DateTime64(3)} AND timestamp < {end:DateTime64(3)}
        GROUP BY action_type, resource_type""", p)
    holds = _rows(client, """
        SELECT argMax(reason, updated_at) AS reason, argMax(status, updated_at) AS status,
               argMax(start_date, updated_at) AS start_date, argMax(end_date, updated_at) AS end_date
        FROM legal_holds_mt WHERE customer_id = {tenant:String} GROUP BY id ORDER BY start_date""", p)
    return {"users": users, "api_keys": keys, "audit": audit, "legal_holds": holds}


def _settings_evidence(tenant_id: str, end: datetime) -> Dict[str, Any]:
    """The session policy, the immutable audit log and the key settings (Phase 6), each optional."""
    out: Dict[str, Any] = {}
    client = _client()
    try:
        from access.policy import PolicyStore

        out["session_policy"] = PolicyStore(client).get(tenant_id)
    except Exception:  # noqa: BLE001 - migration 056 not applied
        pass
    try:
        rows = client.query("SELECT count(), max(created_at) FROM audit_segments_mt WHERE customer_id = {t:String}",
                            parameters={"t": tenant_id}).result_rows
        n, last = rows[0]
        stale = not last or (end.replace(tzinfo=None) - last.replace(tzinfo=None)) > timedelta(days=1)
        out["audit_chain"] = {"segments": int(n), "last_sealed": str(last) if n else None, "stale": bool(stale)}
    except Exception:  # noqa: BLE001 - migration 058 not applied
        pass
    try:
        import cmk

        key = cmk.KeyStore(client).get(tenant_id)
        out["cmk"] = key.public() if key else {}
    except Exception:  # noqa: BLE001 - migration 059 not applied
        pass
    return out


async def gather_compliance(tenant_id: str, start: datetime, end: datetime) -> Dict[str, Any]:
    from services.case_service import CaseService
    from tier_manager import TierManager

    import storage_tiers as st

    records = await asyncio.to_thread(_compliance_records, tenant_id, start, end)
    records.update(await asyncio.to_thread(_settings_evidence, tenant_id, end))
    policies = await asyncio.to_thread(lambda: TierManager(_client(), None, st.load_config()).policies(tenant_id))
    return {"tenant": tenant_id, "start": start, "end": end, "generated_at": datetime.now(timezone.utc),
            "retention": [p.__dict__ for p in policies.values()],
            "case_metrics": await CaseService().metrics(tenant_id, max(1, (end - start).days)), **records}


def render(report: Dict[str, Any], fmt: str):
    if fmt == "pdf":
        return reports.to_pdf(report)
    if fmt == "csv":
        return reports.to_csv(report).encode()
    raise ValueError(fmt)


@router.get("/attack-navigator")
async def attack_navigator(customer_id: str = MiddlewareTenant):
    try:
        layer = reports.navigator_layer(await _coverage(customer_id), customer_id, datetime.now(timezone.utc))
    except Exception as e:
        raise internal_error(e, "Failed to export coverage", customer_id=customer_id)
    return JSONResponse(layer, headers={"Content-Disposition": 'attachment; filename="logforge-coverage-layer.json"'})


@router.get("/soc")
async def soc_report(customer_id: str = MiddlewareTenant, days: int = Query(30, ge=1, le=366),
                     format: str = Query("json", pattern="^(json|csv|pdf)$")):
    end = datetime.now(timezone.utc)
    try:
        report = reports.build(await gather(customer_id, end - timedelta(days=days), end))
    except Exception as e:
        raise internal_error(e, "Failed to build the report", customer_id=customer_id)
    if format == "json":
        return report
    name = f"logforge-soc-report-{report['period']['end']}.{format}"
    return Response(render(report, format), media_type=CONTENT[format],
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/compliance")
async def compliance_report(customer_id: str = MiddlewareTenant, days: int = Query(90, ge=1, le=366),
                            format: str = Query("json", pattern="^(json|csv|pdf)$"),
                            framework: str = Query("soc2_iso27001", pattern="^(soc2_iso27001|pci_dss|hipaa)$")):
    """Evidence for SOC 2 and ISO 27001 controls: access review, API keys, audit
    trail, retention, legal holds and incident response. framework=pci_dss or
    hipaa adds that framework's controls, checked against the same records."""
    end = datetime.now(timezone.utc)
    try:
        report = reports.build_compliance(await gather_compliance(customer_id, end - timedelta(days=days), end),
                                          framework)
    except Exception as e:
        raise internal_error(e, "Failed to build the report", customer_id=customer_id)
    if format == "json":
        return report
    suffix = "" if framework == "soc2_iso27001" else f"-{framework}"
    name = f"logforge-compliance-report{suffix}-{report['period']['end']}.{format}"
    return Response(render(report, format), media_type=CONTENT[format],
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# -- schedules ------------------------------------------------------------------------------

def _schedules(tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
    where = "WHERE customer_id = {tenant:String}" if tenant_id else ""
    rows = _client().query(
        "SELECT customer_id, id, argMax(name, updated_at), argMax(every, updated_at), argMax(hour, updated_at), "
        "argMax(format, updated_at), argMax(integration_id, updated_at), argMax(recipients, updated_at), "
        "argMax(enabled, updated_at), argMax(last_sent, updated_at), argMax(last_error, updated_at) "
        f"FROM report_schedules_mt {where} GROUP BY customer_id, id HAVING argMax(deleted, updated_at) = 0",
        parameters={"tenant": tenant_id} if tenant_id else None).result_rows
    keys = ["tenant_id", "id", "name", "every", "hour", "format", "integration_id", "recipients", "enabled",
            "last_sent", "last_error"]
    return [dict(zip(keys, r)) for r in rows]


def _save(tenant_id: str, s: Dict[str, Any], user: str, deleted: bool = False) -> None:
    # client.insert, not a bound INSERT ... SELECT: bound String parameters can't carry newlines (error text)
    _client().insert("report_schedules_mt", [[
        tenant_id, s["id"], s["name"], s["every"], int(s["hour"]), s["format"], s["integration_id"],
        list(s["recipients"]), int(s.get("enabled", True)), int(deleted), s.get("last_sent"),
        s.get("last_error") or "", user]],
        column_names=["customer_id", "id", "name", "every", "hour", "format", "integration_id", "recipients",
                      "enabled", "deleted", "last_sent", "last_error", "updated_by"])


def _public(s: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: v for k, v in s.items() if k != "tenant_id"}
    out["last_sent"] = s["last_sent"].isoformat() if isinstance(s.get("last_sent"), datetime) else s.get("last_sent")
    out["enabled"] = bool(s.get("enabled"))
    return out


async def send(tenant_id: str, schedule: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    from integrations import actions
    from integrations.store import IntegrationStore

    now = now or datetime.now(timezone.utc)
    integration = await asyncio.to_thread(IntegrationStore(_client()).get, tenant_id, schedule["integration_id"], True)
    if not integration or integration["kind"] != "email":
        result = actions.ActionResult(False, error="the schedule's integration is missing or isn't email")
    else:
        start, end = reports.window(schedule, now)
        report = reports.build(await gather(tenant_id, start, end))
        data = render(report, schedule["format"])
        p = report["period"]
        inputs = {"to": schedule["recipients"], "subject": f"{schedule['name']}: {p['start']} to {p['end']}",
                  "body": f"The Logforge security operations report for {p['start']} to {p['end']} is attached.",
                  "attachments": [{"filename": f"logforge-soc-report-{p['end']}.{schedule['format']}",
                                   "content_type": CONTENT[schedule["format"]],
                                   "content_b64": base64.b64encode(data).decode()}]}
        result = await actions.run("email", integration["config"], integration["secrets"], inputs, {}, render=False)
    updated = {**schedule, "last_error": "" if result.ok else result.error}
    if result.ok:
        updated["last_sent"] = now
    await asyncio.to_thread(_save, tenant_id, updated, "report-scheduler")
    return result.to_dict()


@router.get("/schedules")
async def list_schedules(customer_id: str = MiddlewareTenant) -> Dict[str, Any]:
    return {"schedules": [_public(s) for s in await asyncio.to_thread(_schedules, customer_id)]}


@router.post("/schedules", status_code=201)
async def create_schedule(body: ScheduleBody, request: Request, customer_id: str = MiddlewareTenant):
    s = {"id": uuid.uuid4().hex, **body.model_dump()}
    await asyncio.to_thread(_save, customer_id, s, str(getattr(getattr(request.state, "user", None), "id", "")))
    return {"schedule": _public({**s, "last_sent": None, "last_error": ""})}


async def _one(tenant_id: str, sid: str) -> Dict[str, Any]:
    found = next((s for s in await asyncio.to_thread(_schedules, tenant_id) if s["id"] == sid), None)
    if not found:
        raise HTTPException(status_code=404, detail="No such schedule")
    return found


@router.put("/schedules/{schedule_id}")
async def update_schedule(schedule_id: str, body: ScheduleBody, request: Request,
                          customer_id: str = MiddlewareTenant):
    found = await _one(customer_id, schedule_id)
    s = {**found, **body.model_dump()}
    await asyncio.to_thread(_save, customer_id, s, str(getattr(getattr(request.state, "user", None), "id", "")))
    return {"schedule": _public(s)}


@router.delete("/schedules/{schedule_id}")
async def delete_schedule(schedule_id: str, request: Request, customer_id: str = MiddlewareTenant):
    found = await _one(customer_id, schedule_id)
    await asyncio.to_thread(_save, customer_id, found, "", True)
    return {"deleted": schedule_id}


@router.post("/schedules/{schedule_id}/send")
async def send_now(schedule_id: str, customer_id: str = MiddlewareTenant):
    return {"result": await send(customer_id, await _one(customer_id, schedule_id))}


async def loop() -> None:
    while True:
        await asyncio.sleep(TICK_SECONDS)
        try:
            import scheduler_lease

            if not await scheduler_lease.acquire("reports", TICK_SECONDS):
                continue
            now = datetime.now(timezone.utc)
            for s in await asyncio.to_thread(_schedules):
                last = s.get("last_sent")
                if last is not None and last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                if s["enabled"] and reports.due(s, last, now):
                    await send(s["tenant_id"], s, now)
        except Exception as e:
            logger.error("Report scheduler failed: %s", e)


def start() -> bool:
    if os.getenv("LOGFORGE_REPORT_SCHEDULER", "on").lower() in ("off", "false", "0"):
        return False
    asyncio.create_task(loop())
    return True
