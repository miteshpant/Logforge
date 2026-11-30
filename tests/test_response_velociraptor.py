"""Velociraptor response actions (apps/api/integrations/response_velociraptor.py) against an in-process gRPC
server speaking Velociraptor's own API definition (pyvelociraptor): the real wire format, a fake server."""

import asyncio
import json
import os
import sys
from concurrent import futures

import grpc
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "api"))

from pyvelociraptor import api_pb2, api_pb2_grpc  # noqa: E402

from integrations import response_velociraptor as velo  # noqa: E402

API_CONFIG = """ca_certificate: |
  -----BEGIN CERTIFICATE-----
  test
  -----END CERTIFICATE-----
client_cert: |
  -----BEGIN CERTIFICATE-----
  test
  -----END CERTIFICATE-----
client_private_key: |
  -----BEGIN RSA PRIVATE KEY-----
  test
  -----END RSA PRIVATE KEY-----
api_connection_string: 127.0.0.1:8001
name: logforge
"""
CLIENTS = [{"client_id": "C.1a2b3c", "hostname": "WS-042", "os": "windows"},
           {"client_id": "C.9f8e7d", "hostname": "web-01", "os": "linux"},
           {"client_id": "C.dup1", "hostname": "kiosk", "os": "windows"},
           {"client_id": "C.dup2", "hostname": "kiosk", "os": "windows"}]


class FakeVelociraptor(api_pb2_grpc.APIServicer):
    def __init__(self):
        self.queries = []

    def Query(self, request, context):
        env = {e.key: e.value for e in request.env}
        vql = request.Query[0].VQL
        self.queries.append((vql, env))
        if "Hostname" in env:  # never interpolated into the VQL itself
            assert env["Hostname"] not in vql
            rows = [c for c in CLIENTS if c["hostname"].lower() == env["Hostname"].lower()]
        else:
            rows = [{"flow_id": f"F.{len(self.queries)}"}]
        yield api_pb2.VQLResponse(Response=json.dumps(rows), Columns=list(rows[0]) if rows else [])


@pytest.fixture
def server():
    fake = FakeVelociraptor()
    srv = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
    api_pb2_grpc.add_APIServicer_to_server(fake, srv)
    port = srv.add_insecure_port("127.0.0.1:0")
    srv.start()
    velo.use_channel_factory(lambda cfg: grpc.insecure_channel(f"127.0.0.1:{port}"))
    yield fake
    velo.use_channel_factory(None)
    srv.stop(None)


def run(op, target, params=None, dry_run=False):
    from integrations.response import PROVIDERS

    operation = PROVIDERS["velociraptor"].operations[op]
    return asyncio.run(operation.run({}, {"api_config_yaml": API_CONFIG}, target, params or {}, None, dry_run, {}))


def test_quarantine_and_release(server):
    dry = run("quarantine_host", "ws-042", dry_run=True)
    assert dry.ok and dry.output == {"would": "quarantine", "client_id": "C.1a2b3c",
                                     "artifact": "Windows.Remediation.Quarantine"}
    done = run("quarantine_host", "WS-042")
    assert done.ok and done.output["flow_id"] and done.undo_state == {"client_id": "C.1a2b3c"}
    vql, env = server.queries[-1]
    assert "collect_client" in vql and env == {"ClientId": "C.1a2b3c", "Artifact": "Windows.Remediation.Quarantine",
                                               "Env": "{}"}
    released = run("release_host", "WS-042")
    assert released.ok and json.loads(server.queries[-1][1]["Env"]) == {"RemovePolicy": "Y"}
    linux = run("quarantine_host", "web-01")
    assert linux.output["artifact"] == "Linux.Remediation.Quarantine"


def test_unknown_or_ambiguous_hosts_are_refused(server):
    assert "knows no client" in run("quarantine_host", "nope").error
    assert "matches 2" in run("quarantine_host", "kiosk").error
    injected = run("quarantine_host", "x' OR 1=1 --")
    assert not injected.ok and "knows no client" in injected.error


def test_triage_collection(server):
    out = run("collect_triage", "web-01", {"artifact": "Linux.Sys.Pslist", "parameters": {"ProcessRegex": "kworker"}})
    assert out.ok and out.output["artifact"] == "Linux.Sys.Pslist"
    assert json.loads(server.queries[-1][1]["Env"]) == {"ProcessRegex": "kworker"}
    from integrations.response import PROVIDERS

    assert PROVIDERS["velociraptor"].operations["collect_triage"].undo is None
    assert PROVIDERS["velociraptor"].operations["quarantine_host"].undo == "release_host"


def test_bad_api_config_and_server_errors(server):
    from integrations.response import PROVIDERS

    op = PROVIDERS["velociraptor"].operations["quarantine_host"]
    bad = asyncio.run(op.run({}, {"api_config_yaml": "name: x"}, "WS-042", {}, None, False, {}))
    assert not bad.ok and "lacks ca_certificate" in bad.error
    velo.use_channel_factory(lambda cfg: grpc.insecure_channel("127.0.0.1:1"))  # nothing listening
    down = run("quarantine_host", "WS-042")
    assert not down.ok and "Velociraptor refused" in down.error
