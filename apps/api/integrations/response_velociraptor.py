"""
Velociraptor response actions (enterprise plan Phase 8, docs/endpoint.md#velociraptor).

For hosts with only open tools: Velociraptor's own server API (gRPC with mutual TLS), through an API
client made for Logforge (`velociraptor config api_client --name logforge --role investigator,...`).
Its whole api.config.yaml is the one secret; values reach VQL as environment variables, never pasted
into a query.

| Operation | What it runs | Undo |
|---|---|---|
| quarantine_host | `Windows.Remediation.Quarantine` / `Linux.Remediation.Quarantine` / `MacOS...` | release_host |
| release_host | the same artifact with RemovePolicy=Y | quarantine_host |
| collect_triage | a collection (default: `Windows.KapeFiles.Targets` or `Linux.Collection.Triage` style, or `params.artifact`) | irreversible, changes nothing |

The target is the host name, looked up with clients(search="host:..."); a name matching several
clients is refused. A dry run looks the host up and names the artifact it would run. The quarantine
artifacts keep the host talking to the Velociraptor server, so release works while it is cut off.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Dict, List, Optional

from .response import OpResult, Operation, Provider, ResponseError, register

QUARANTINE = {"windows": "Windows.Remediation.Quarantine", "linux": "Linux.Remediation.Quarantine",
              "darwin": "MacOS.Remediation.Quarantine"}
TRIAGE = {"windows": "Windows.KapeFiles.Targets", "linux": "Linux.Search.FileFinder", "darwin": "MacOS.Search.FileFinder"}
FIND_CLIENT = ("SELECT client_id, os_info.hostname AS hostname, os_info.system AS os FROM clients(search='host:' + Hostname) "
               "WHERE lowcase(string=hostname) = lowcase(string=Hostname)")
COLLECT = ("SELECT collect_client(client_id=ClientId, artifacts=Artifact, env=parse_json(data=Env)).flow_id AS flow_id "
           "FROM scope()")


def _api_config(secrets: Dict[str, str]) -> Dict[str, str]:
    import yaml

    try:
        cfg = yaml.safe_load(secrets.get("api_config_yaml") or "") or {}
    except yaml.YAMLError:
        raise ResponseError("api_config_yaml isn't YAML (use the file `velociraptor config api_client` writes)") from None
    missing = [k for k in ("ca_certificate", "client_cert", "client_private_key", "api_connection_string") if not cfg.get(k)]
    if missing:
        raise ResponseError(f"api_config_yaml lacks {', '.join(missing)}")
    return cfg


def _channel(cfg: Dict[str, str]):
    """A mutual-TLS gRPC channel to the server, checking its certificate against the deployment's CA
    (Velociraptor names its server certificate VelociraptorServer)."""
    import grpc

    creds = grpc.ssl_channel_credentials(root_certificates=cfg["ca_certificate"].encode(),
                                         private_key=cfg["client_private_key"].encode(),
                                         certificate_chain=cfg["client_cert"].encode())
    return grpc.secure_channel(cfg["api_connection_string"], creds,
                               options=(("grpc.ssl_target_name_override", "VelociraptorServer"),))


ChannelFactory = Callable[[Dict[str, str]], Any]
_factory: ChannelFactory = _channel


def use_channel_factory(factory: Optional[ChannelFactory]) -> None:
    """Tests: where gRPC channels come from."""
    global _factory
    _factory = factory or _channel


def query(cfg: Dict[str, str], vql: str, env: Dict[str, str], org_id: str = "", timeout: float = 60) -> List[Dict[str, Any]]:
    """Rows of one VQL query (blocking: called in a thread)."""
    from pyvelociraptor import api_pb2, api_pb2_grpc

    request = api_pb2.VQLCollectorArgs(
        max_wait=1, max_row=1000, timeout=int(timeout), org_id=org_id,
        env=[api_pb2.VQLEnv(key=k, value=str(v)) for k, v in env.items()],
        Query=[api_pb2.VQLRequest(Name="logforge", VQL=vql)])
    rows: List[Dict[str, Any]] = []
    channel = _factory(cfg)
    try:
        for response in api_pb2_grpc.APIStub(channel).Query(request, timeout=timeout):
            if response.Response:
                rows.extend(json.loads(response.Response))
    except Exception as e:  # noqa: BLE001 - grpc.RpcError and friends
        details = getattr(e, "details", lambda: "")() or str(e)
        raise ResponseError(f"Velociraptor refused: {str(details)[:300]}") from None
    finally:
        close = getattr(channel, "close", None)
        if close:
            close()
    return rows


async def _client(cfg, config, target: str) -> Dict[str, Any]:
    rows = await asyncio.to_thread(query, cfg, FIND_CLIENT, {"Hostname": target}, str(config.get("org_id") or ""))
    if not rows:
        raise ResponseError(f"Velociraptor knows no client {target!r}")
    if len(rows) > 1:
        raise ResponseError(f"{target!r} matches {len(rows)} Velociraptor clients")
    return rows[0]


def _os(client: Dict[str, Any]) -> str:
    return str(client.get("os") or "").lower()


async def _collect(cfg, config, client_id: str, artifact: str, env: Dict[str, str]) -> str:
    rows = await asyncio.to_thread(query, cfg, COLLECT, {"ClientId": client_id, "Artifact": artifact,
                                                         "Env": json.dumps(env)}, str(config.get("org_id") or ""))
    flow = (rows[0] if rows else {}).get("flow_id")
    if not flow:
        raise ResponseError(f"Velociraptor didn't schedule {artifact}")
    return str(flow)


def _quarantine(remove: bool):
    async def run(config, secrets, target, params, http, dry_run, undo_state):
        try:
            cfg = _api_config(secrets)
            client = await _client(cfg, config, target)
            artifact = QUARANTINE.get(_os(client))
            if not artifact:
                raise ResponseError(f"no quarantine artifact for {client.get('os') or 'this OS'}")
            if dry_run:
                return OpResult(True, {"would": "release" if remove else "quarantine", "client_id": client["client_id"],
                                       "artifact": artifact})
            flow = await _collect(cfg, config, client["client_id"], artifact, {"RemovePolicy": "Y"} if remove else {})
            return OpResult(True, {"client_id": client["client_id"], "artifact": artifact, "flow_id": flow},
                            undo_state={"client_id": client["client_id"]})
        except ResponseError as e:
            return OpResult(False, error=str(e))
    return run


async def _triage(config, secrets, target, params, http, dry_run, undo_state):
    try:
        cfg = _api_config(secrets)
        client = await _client(cfg, config, target)
        artifact = str(params.get("artifact") or TRIAGE.get(_os(client)) or "Generic.Client.Info")
        if dry_run:
            return OpResult(True, {"would": "collect", "client_id": client["client_id"], "artifact": artifact})
        env = {str(k): str(v) for k, v in (params.get("parameters") or {}).items()}
        flow = await _collect(cfg, config, client["client_id"], artifact, env)
        return OpResult(True, {"client_id": client["client_id"], "artifact": artifact, "flow_id": flow})
    except ResponseError as e:
        return OpResult(False, error=str(e))


register(Provider("velociraptor", "Velociraptor", (), ("api_config_yaml",), {o.name: o for o in [
    Operation("quarantine_host", "host", "Quarantine the host", _quarantine(False), undo="release_host",
              note="Blocks all traffic except to the Velociraptor server, so it can be released."),
    Operation("release_host", "host", "Release from quarantine", _quarantine(True), undo="quarantine_host"),
    Operation("collect_triage", "host", "Collect triage artifacts", _triage,
              note="Schedules a collection (params.artifact, params.parameters); changes nothing on the host."),
]}))
