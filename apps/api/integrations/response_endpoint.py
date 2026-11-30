"""
Endpoint response actions (enterprise plan Phase 4, docs/response.md#endpoint).

| Provider | Operation | Undo |
|---|---|---|
| CrowdStrike Falcon | contain_host | lift_containment |
| CrowdStrike Falcon | kill_process (Real Time Response `kill <pid>`) | irreversible |
| Defender for Endpoint | isolate_host (full or selective) | release_host |
| Defender for Endpoint | stop_and_quarantine_file (a SHA-1 on that machine) | irreversible |
| Defender for Endpoint | collect_investigation_package | irreversible, changes nothing |
| Defender for Endpoint | kill_process (Live Response: the library script `kill_script`, the pid as its argument) | irreversible |
| SentinelOne | disconnect_host | reconnect_host |
| SentinelOne | kill_process (threat mitigation `kill`: the processes of a threat SentinelOne detected) | irreversible |
| SentinelOne | quarantine_threat | unquarantine_threat |

Neither Defender's nor SentinelOne's API kills a process by id directly. Defender's Live Response API
runs scripts from the tenant's library: upload `integrations/scripts/logforge-kill-process.ps1` there
once (Settings → Endpoints → Live response library) and the action runs it with the pid. SentinelOne
kills the processes of a threat it detected, by the threat id (an alert from the SentinelOne pack
carries it).

The target is the host name (or the vendor's device id); it is looked up
first, so a dry run checks the host is known to the EDR and the credentials
work. A host name matching several devices is refused rather than guessed.
"""

from __future__ import annotations

from typing import Any, Dict, List
from urllib.parse import quote

from .response import OpResult, Operation, Provider, ResponseError, call, client_credentials, register


def _one(ids: List[str], target: str, vendor: str) -> str:
    if not ids:
        raise ResponseError(f"{vendor} knows no host {target!r}")
    if len(ids) > 1:
        raise ResponseError(f"{target!r} matches {len(ids)} {vendor} devices: give the device id")
    return ids[0]


# -- CrowdStrike Falcon (OAuth2 API client with Hosts: write, Real time response (admin): write) ----

def _cs_base(config) -> str:
    return str(config.get("base_url") or "https://api.crowdstrike.com").rstrip("/")


async def _cs_headers(http, config, secrets) -> Dict[str, str]:
    token = await client_credentials(http, f"{_cs_base(config)}/oauth2/token", config["client_id"],
                                     secrets["client_secret"])
    return {"Authorization": f"Bearer {token}", "Accept": "application/json"}


async def _cs_device(http, config, headers, target: str) -> str:
    if len(target) == 32 and all(c in "0123456789abcdef" for c in target.lower()):
        return target.lower()
    name = target.replace("'", "")
    body = (await call(http, "GET", f"{_cs_base(config)}/devices/queries/devices/v1",
                       params={"filter": f"hostname:'{name}'"}, headers=headers)).json()
    return _one(body.get("resources") or [], target, "CrowdStrike")


def _cs_action(action_name: str, label: str):
    async def run(config, secrets, target, params, http, dry_run, undo_state):
        try:
            headers = await _cs_headers(http, config, secrets)
            device = await _cs_device(http, config, headers, target)
            if dry_run:
                return OpResult(True, {"device_id": device, "would": label})
            body = (await call(http, "POST", f"{_cs_base(config)}/devices/entities/devices-actions/v2",
                               params={"action_name": action_name}, json={"ids": [device]}, headers=headers)).json()
            if body.get("errors"):
                raise ResponseError(f"CrowdStrike: {body['errors'][0].get('message')}")
            return OpResult(True, {"device_id": device}, undo_state={"device_id": device})
        except ResponseError as e:
            return OpResult(False, error=str(e))
    return run


async def _cs_kill(config, secrets, target, params, http, dry_run, undo_state):
    try:
        pid = str(params.get("pid") or "")
        if not pid.isdigit():
            raise ResponseError("kill_process needs params.pid (the process id on that host)")
        headers = await _cs_headers(http, config, secrets)
        device = await _cs_device(http, config, headers, target)
        if dry_run:
            return OpResult(True, {"device_id": device, "would": f"kill {pid}"})
        base = _cs_base(config)
        session = (await call(http, "POST", f"{base}/real-time-response/entities/sessions/v1",
                              json={"device_id": device, "queue_offline": False}, headers=headers)).json()
        session_id = (session.get("resources") or [{}])[0].get("session_id")
        if not session_id:
            raise ResponseError("CrowdStrike opened no Real Time Response session (is the host online?)")
        result = (await call(http, "POST", f"{base}/real-time-response/entities/active-responder-command/v1",
                             json={"base_command": "kill", "command_string": f"kill {pid}", "session_id": session_id},
                             headers=headers)).json()
        return OpResult(True, {"device_id": device, "session_id": session_id,
                               "cloud_request_id": (result.get("resources") or [{}])[0].get("cloud_request_id")})
    except ResponseError as e:
        return OpResult(False, error=str(e))


register(Provider("crowdstrike", "CrowdStrike Falcon", ("client_id",), ("client_secret",), {o.name: o for o in [
    Operation("contain_host", "host", "Network-contain the host", _cs_action("contain", "contain"),
              undo="lift_containment", note="The host keeps talking to the Falcon cloud only."),
    Operation("lift_containment", "host", "Lift network containment", _cs_action("lift_containment", "lift"),
              undo="contain_host"),
    Operation("kill_process", "process", "Kill a process (Real Time Response)", _cs_kill,
              note="params.pid on the target host; cannot be undone."),
]}))


# -- Microsoft Defender for Endpoint (app with Machine.Isolate, Machine.StopAndQuarantine, ...) -----

MDE = "https://api.securitycenter.microsoft.com/api"


async def _mde_headers(http, config, secrets) -> Dict[str, str]:
    token = await client_credentials(http, f"https://login.microsoftonline.com/{config['tenant_id']}/oauth2/v2.0/token",
                                     config["client_id"], secrets["client_secret"],
                                     scope="https://api.securitycenter.microsoft.com/.default")
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


async def _mde_machine(http, headers, target: str) -> Dict[str, Any]:
    if len(target) == 40 and all(c in "0123456789abcdef" for c in target.lower()):
        return (await call(http, "GET", f"{MDE}/machines/{target}", headers=headers)).json()
    name = target.lower().replace("'", "")
    machines = (await call(http, "GET", f"{MDE}/machines", headers=headers,
                           params={"$filter": f"computerDnsName eq '{name}'"})).json().get("value") or []
    if not machines and "." not in name:  # a short name: match the start of the FQDN
        machines = (await call(http, "GET", f"{MDE}/machines", headers=headers,
                               params={"$filter": f"startswith(computerDnsName,'{name}.')"})).json().get("value") or []
    return {m["id"]: m for m in machines}[_one([m["id"] for m in machines], target, "Defender")]


def _mde_action(path: str, label: str, body_for=None):
    async def run(config, secrets, target, params, http, dry_run, undo_state):
        try:
            headers = await _mde_headers(http, config, secrets)
            machine = await _mde_machine(http, headers, target)
            out = {"machine_id": machine["id"], "health": machine.get("healthStatus")}
            body = body_for(params) if body_for else {}
            body["Comment"] = str(params.get("reason") or "Logforge response action")[:1000]
            if dry_run:
                return OpResult(True, {**out, "would": label})
            result = (await call(http, "POST", f"{MDE}/machines/{machine['id']}/{path}", headers=headers,
                                 json=body)).json()
            return OpResult(True, {**out, "machine_action_id": result.get("id"), "status": result.get("status")},
                            undo_state={"machine_id": machine["id"]})
        except ResponseError as e:
            return OpResult(False, error=str(e))
    return run


def _isolation(params) -> Dict[str, Any]:
    kind = str(params.get("isolation") or "Full")
    if kind not in ("Full", "Selective"):
        raise ResponseError("params.isolation is Full or Selective")
    return {"IsolationType": kind}


def _sha1(params) -> Dict[str, Any]:
    sha1 = str(params.get("sha1") or "").lower()
    if len(sha1) != 40:
        raise ResponseError("stop_and_quarantine_file needs params.sha1 (the file's SHA-1)")
    return {"Sha1": sha1}


KILL_SCRIPT = "logforge-kill-process.ps1"


async def _mde_kill(config, secrets, target, params, http, dry_run, undo_state):
    try:
        pid = str(params.get("pid") or "")
        if not pid.isdigit():
            raise ResponseError("kill_process needs params.pid (the process id on that machine)")
        script = str(config.get("kill_script") or KILL_SCRIPT)
        headers = await _mde_headers(http, config, secrets)
        machine = await _mde_machine(http, headers, target)
        out = {"machine_id": machine["id"], "health": machine.get("healthStatus"), "script": script}
        if dry_run:
            return OpResult(True, {**out, "would": f"run {script} {pid}"})
        body = {"Commands": [{"type": "RunScript", "params": [{"key": "ScriptName", "value": script},
                                                              {"key": "Args", "value": pid}]}],
                "Comment": str(params.get("reason") or "Logforge response action")[:1000]}
        result = (await call(http, "POST", f"{MDE}/machines/{machine['id']}/runliveresponse", headers=headers,
                             json=body)).json()
        return OpResult(True, {**out, "machine_action_id": result.get("id"), "status": result.get("status")})
    except ResponseError as e:
        return OpResult(False, error=str(e))


register(Provider("defender_endpoint", "Microsoft Defender for Endpoint", ("tenant_id", "client_id"),
                  ("client_secret",), {o.name: o for o in [
    Operation("isolate_host", "host", "Isolate the machine", _mde_action("isolate", "isolate", _isolation),
              undo="release_host", note="Full isolation leaves only the Defender service connected; Selective "
                                        "also keeps Outlook, Teams and Skype."),
    Operation("release_host", "host", "Release from isolation", _mde_action("unisolate", "release"),
              undo="isolate_host"),
    Operation("stop_and_quarantine_file", "file", "Stop and quarantine a file",
              _mde_action("StopAndQuarantineFile", "stop and quarantine", _sha1),
              note="Stops the processes and quarantines the file (params.sha1); restore it from the Defender "
                   "portal if needed."),
    Operation("collect_investigation_package", "host", "Collect an investigation package",
              _mde_action("collectInvestigationPackage", "collect"),
              note="Collects forensic data; nothing on the machine changes."),
    Operation("kill_process", "process", "Kill a process (Live Response)", _mde_kill,
              note="Runs the Live Response library script (config kill_script, default logforge-kill-process.ps1) "
                   "with params.pid; needs Machine.LiveResponse; cannot be undone."),
]}))


# -- SentinelOne (API token) ---------------------------------------------------------------------------

def _s1(config, secrets):
    return str(config["console_url"]).rstrip("/"), {"Authorization": f"ApiToken {secrets['api_token']}",
                                                     "Content-Type": "application/json"}


def _s1_action(path: str, label: str):
    async def run(config, secrets, target, params, http, dry_run, undo_state):
        try:
            base, headers = _s1(config, secrets)
            agents = (await call(http, "GET", f"{base}/web/api/v2.1/agents", headers=headers,
                                 params={"computerName": target} if not target.isdigit() else {"ids": target})
                      ).json().get("data") or []
            agent = _one([a["id"] for a in agents], target, "SentinelOne")
            if dry_run:
                return OpResult(True, {"agent_id": agent, "would": label})
            result = (await call(http, "POST", f"{base}/web/api/v2.1/agents/actions/{path}", headers=headers,
                                 json={"filter": {"ids": [agent]}})).json()
            affected = (result.get("data") or {}).get("affected", 0)
            if not affected:
                raise ResponseError("SentinelOne affected no agent")
            return OpResult(True, {"agent_id": agent, "affected": affected}, undo_state={"agent_id": agent})
        except ResponseError as e:
            return OpResult(False, error=str(e))
    return run


def _s1_threat(path: str, label: str):
    """A mitigation on one threat SentinelOne detected (the target is its threat id)."""
    async def run(config, secrets, target, params, http, dry_run, undo_state):
        try:
            if not str(target).isdigit():
                raise ResponseError("the target is a SentinelOne threat id")
            base, headers = _s1(config, secrets)
            threats = (await call(http, "GET", f"{base}/web/api/v2.1/threats", headers=headers,
                                  params={"ids": target})).json().get("data") or []
            threat = {t["id"]: t for t in threats}.get(_one([t["id"] for t in threats], target, "SentinelOne"))
            info = threat.get("threatInfo") or {}
            out = {"threat_id": threat["id"], "threat_name": info.get("threatName"),
                   "agent": (threat.get("agentRealtimeInfo") or {}).get("agentComputerName")}
            if dry_run:
                return OpResult(True, {**out, "would": label})
            result = (await call(http, "POST", f"{base}/web/api/v2.1/threats/mitigate/{path}", headers=headers,
                                 json={"filter": {"ids": [threat["id"]]}})).json()
            affected = (result.get("data") or {}).get("affected", 0)
            if not affected:
                raise ResponseError("SentinelOne affected no threat")
            return OpResult(True, {**out, "affected": affected}, undo_state={"threat_id": threat["id"]})
        except ResponseError as e:
            return OpResult(False, error=str(e))
    return run


register(Provider("sentinelone", "SentinelOne", ("console_url",), ("api_token",), {o.name: o for o in [
    Operation("disconnect_host", "host", "Disconnect from the network", _s1_action("disconnect", "disconnect"),
              undo="reconnect_host", note="The agent keeps its management connection."),
    Operation("reconnect_host", "host", "Reconnect to the network", _s1_action("connect", "reconnect"),
              undo="disconnect_host"),
    Operation("kill_process", "threat", "Kill the threat's processes", _s1_threat("kill", "kill"),
              note="Kills every process of the threat (the target is its threat id); cannot be undone."),
    Operation("quarantine_threat", "threat", "Quarantine the threat's files", _s1_threat("quarantine", "quarantine"),
              undo="unquarantine_threat"),
    Operation("unquarantine_threat", "threat", "Restore the threat's files from quarantine",
              _s1_threat("un-quarantine", "restore"), undo="quarantine_threat"),
]}))
