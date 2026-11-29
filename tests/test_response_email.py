"""
Email purge (apps/api/integrations/response_email.py) against fake Graph and Gmail APIs.
"""

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "api"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))

from integrations import response, response_email as re_  # noqa: E402
from test_response_actions import MemoryStore, http_for  # noqa: E402

MID = "<phish-77@bad.example>"


def run(coro):
    return asyncio.run(coro)


def test_inputs_are_checked():
    assert re_.message_id("phish-77@bad.example") == MID
    with pytest.raises(response.ResponseError):
        re_.message_id("not a message id")
    assert re_.mailboxes({"mailboxes": ["Ana@Acme.example", "ana@acme.example"]}) == ["ana@acme.example"]
    with pytest.raises(response.ResponseError, match="params.mailboxes"):
        re_.mailboxes({})
    with pytest.raises(response.ResponseError, match="not mailbox"):
        re_.mailboxes({"mailboxes": ["x' or 1 eq 1"]})


class FakeGraph:
    def __init__(self):
        self.folders = {"ana@acme.example": {"m1": "inbox-ana"}, "ben@acme.example": {"m2": "folder-ben"},
                        "cy@acme.example": {}}
        self.moves = []

    def __call__(self, request):
        if request.url.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "g", "expires_in": 3600})
        box = request.url.path.split("/")[3]
        if request.method == "GET":
            assert request.url.params["$filter"] == f"internetMessageId eq '{MID}'"
            return httpx.Response(200, json={"value": [{"id": i, "parentFolderId": f}
                                                       for i, f in self.folders[box].items()]})
        message = request.url.path.split("/")[5]
        destination = json.loads(request.content)["destinationId"]
        self.moves.append((box, message, destination))
        new_id = message + "-moved" if destination == "recoverableitemsdeletions" else message.replace("-moved", "")
        return httpx.Response(201, json={"id": new_id})


M365 = {"name": "m365", "kind": "m365_mail", "secrets": {"client_secret": "s"},
        "config": {"tenant_id": "t", "client_id": "c"}}
BOXES = {"mailboxes": ["ana@acme.example", "ben@acme.example", "cy@acme.example"]}


def test_m365_purge_every_copy_and_restore_to_its_folder():
    response._TOKENS.clear()
    graph, store = FakeGraph(), MemoryStore()
    dry = run(response.execute(store, "t1", M365, "purge_message", MID, params=BOXES, dry_run=True, http=http_for(graph)))
    assert dry["output"]["copies"] == 2 and graph.moves == []
    done = run(response.execute(store, "t1", M365, "purge_message", MID, params=BOXES, http=http_for(graph)))
    assert done["status"] == "done" and done["output"]["purged"] == 2
    assert {m[2] for m in graph.moves} == {"recoverableitemsdeletions"}
    run(response.undo(store, "t1", done["id"], M365, "ben", http=http_for(graph)))
    assert sorted(graph.moves[2:]) == [("ana@acme.example", "m1-moved", "inbox-ana"),
                                       ("ben@acme.example", "m2-moved", "folder-ben")]


def test_purges_are_rate_limited_harder():
    assert response.Settings().limit("purge_message") == 5


def test_gmail_trash_and_untrash_per_mailbox(monkeypatch):
    import connectors.gcp as gcp

    subjects = []

    async def token(ctx, key_json, scope, subject=""):
        subjects.append(subject)
        return "gm-" + subject

    monkeypatch.setattr(gcp, "google_token", token)
    calls = []

    def gmail(request):
        calls.append((request.headers["Authorization"], request.method, request.url.path))
        if request.method == "GET":
            assert request.url.params["q"] == f"rfc822msgid:{MID}"
            return httpx.Response(200, json={"messages": [{"id": "g1"}]})
        return httpx.Response(200, json={})

    integration = {"name": "gmail", "kind": "gmail", "config": {}, "secrets": {"service_account_json": "{}"}}
    store = MemoryStore()
    done = run(response.execute(store, "t1", integration, "purge_message", MID,
                                params={"mailboxes": ["ana@acme.example"]}, http=http_for(gmail)))
    assert done["status"] == "done", done["error"]
    run(response.undo(store, "t1", done["id"], integration, "ben", http=http_for(gmail)))
    assert [c[2] for c in calls if c[1] == "POST"] == ["/gmail/v1/users/me/messages/g1/trash",
                                                       "/gmail/v1/users/me/messages/g1/untrash"]
    assert set(subjects) == {"ana@acme.example"}  # each mailbox acts as itself (delegation)
