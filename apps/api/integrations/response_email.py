"""
Email response actions (enterprise plan Phase 4, docs/response.md#email).

| Provider | Operation | Undo |
|---|---|---|
| Microsoft 365 (Graph, Mail.ReadWrite application permission) | purge_message: move every copy to Recoverable Items (deletions) | restore_message (back to the folder each copy was in) |
| Google Workspace (Gmail API, domain-wide delegation) | purge_message: move every copy to the trash | restore_message (untrash) |

The target is the message's Internet Message-ID (`<...@...>`, from the
alert's email event); params.mailboxes lists the mailboxes to search (the
recipients), at most MAX_MAILBOXES. Purging is soft: the copies are
recoverable, and undo puts back exactly the ones the purge moved.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List
from urllib.parse import quote

from .response import OpResult, Operation, Provider, ResponseError, call, register
from .response_identity import GRAPH, _graph_headers

MAX_MAILBOXES = 500
_MESSAGE_ID = re.compile(r"^<?[^<>\s]{1,900}@[^<>\s]{1,250}>?$")
_MAILBOX = re.compile(r"^[^@\s'\"]{1,128}@[A-Za-z0-9.-]{1,253}$")


def message_id(target: str) -> str:
    text = target.strip()
    if not _MESSAGE_ID.match(text):
        raise ResponseError(f"{target!r} is not an Internet Message-ID (<local@domain>)")
    return text if text.startswith("<") else f"<{text}>"


def mailboxes(params: Dict[str, Any]) -> List[str]:
    boxes = params.get("mailboxes") or []
    boxes = [boxes] if isinstance(boxes, str) else list(boxes)
    boxes = sorted({str(b).strip().lower() for b in boxes if str(b).strip()})
    if not boxes:
        raise ResponseError("params.mailboxes: the mailboxes to purge from (the message's recipients)")
    if len(boxes) > MAX_MAILBOXES:
        raise ResponseError(f"at most {MAX_MAILBOXES} mailboxes per purge")
    bad = [b for b in boxes if not _MAILBOX.match(b)]
    if bad:
        raise ResponseError(f"not mailbox addresses: {', '.join(bad[:5])}")
    return boxes


# -- Microsoft 365 -------------------------------------------------------------------------------------

async def _m365_find(http, headers, box: str, mid: str) -> List[Dict[str, Any]]:
    odata = mid.replace("'", "''")
    body = (await call(http, "GET", f"{GRAPH}/users/{quote(box)}/messages", headers=headers,
                       params={"$filter": f"internetMessageId eq '{odata}'", "$select": "id,parentFolderId,subject"})
            ).json()
    return body.get("value") or []


async def _m365_purge(config, secrets, target, params, http, dry_run, undo_state):
    try:
        mid, boxes = message_id(target), mailboxes(params)
        headers = await _graph_headers(http, config, secrets)
        found: Dict[str, List[Dict[str, Any]]] = {}
        for box in boxes:
            copies = await _m365_find(http, headers, box, mid)
            if copies:
                found[box] = copies
        if dry_run:
            return OpResult(True, {"message_id": mid, "copies": sum(len(c) for c in found.values()),
                                   "mailboxes": sorted(found), "would": "move to Recoverable Items"})
        moved = []
        for box, copies in found.items():
            for copy in copies:
                result = (await call(http, "POST", f"{GRAPH}/users/{quote(box)}/messages/{copy['id']}/move",
                                     headers=headers, json={"destinationId": "recoverableitemsdeletions"})).json()
                moved.append({"mailbox": box, "id": result.get("id"), "folder": copy.get("parentFolderId")})
        return OpResult(True, {"message_id": mid, "purged": len(moved), "mailboxes": sorted(found)},
                        undo_state={"moved": moved})
    except ResponseError as e:
        return OpResult(False, error=str(e))


async def _m365_restore(config, secrets, target, params, http, dry_run, undo_state):
    try:
        moved = undo_state.get("moved")
        if moved is None:
            raise ResponseError("restore_message undoes a purge: it needs what the purge moved")
        if dry_run:
            return OpResult(True, {"would_restore": len(moved)})
        headers = await _graph_headers(http, config, secrets)
        for item in moved:
            await call(http, "POST", f"{GRAPH}/users/{quote(item['mailbox'])}/messages/{item['id']}/move",
                       headers=headers, json={"destinationId": item.get("folder") or "inbox"})
        return OpResult(True, {"restored": len(moved)})
    except ResponseError as e:
        return OpResult(False, error=str(e))


register(Provider("m365_mail", "Microsoft 365 mail", ("tenant_id", "client_id"), ("client_secret",),
                  {o.name: o for o in [
    Operation("purge_message", "message", "Purge a message from mailboxes", _m365_purge, undo="restore_message",
              note="Every copy moves to Recoverable Items (deletions), out of the user's view; recoverable."),
    Operation("restore_message", "message", "Restore a purged message", _m365_restore),
]}))


# -- Google Workspace (Gmail) ---------------------------------------------------------------------------

GMAIL = "https://gmail.googleapis.com/gmail/v1"
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.modify"


async def _gmail_headers(http, config, secrets, box: str) -> Dict[str, str]:
    from connectors.base import Context
    from connectors.gcp import google_token

    ctx = Context(config=config, secrets=secrets, http=http)
    return {"Authorization": f"Bearer {await google_token(ctx, secrets['service_account_json'], GMAIL_SCOPE, subject=box)}"}


def _gmail(verb: str):
    async def run(config, secrets, target, params, http, dry_run, undo_state):
        try:
            mid = message_id(target)
            boxes = mailboxes(params) if verb == "trash" else sorted({m["mailbox"] for m in undo_state.get("moved", [])})
            if verb == "untrash" and not boxes:
                raise ResponseError("restore_message undoes a purge: it needs what the purge moved")
            moved, found = [], {}
            for box in boxes:
                headers = await _gmail_headers(http, config, secrets, box)
                if verb == "trash":
                    ids = [m["id"] for m in (await call(http, "GET", f"{GMAIL}/users/me/messages", headers=headers,
                                                        params={"q": f"rfc822msgid:{mid}", "includeSpamTrash": "false"})
                                             ).json().get("messages") or []]
                else:
                    ids = [m["id"] for m in undo_state["moved"] if m["mailbox"] == box]
                if ids:
                    found[box] = ids
                if dry_run:
                    continue
                for message in ids:
                    await call(http, "POST", f"{GMAIL}/users/me/messages/{message}/{verb}", headers=headers)
                    moved.append({"mailbox": box, "id": message})
            if dry_run:
                return OpResult(True, {"message_id": mid, "copies": sum(len(v) for v in found.values()),
                                       "mailboxes": sorted(found), "would": verb})
            return OpResult(True, {"message_id": mid, "messages": len(moved), "mailboxes": sorted(found)},
                            undo_state={"moved": moved})
        except Exception as e:
            return OpResult(False, error=str(e))
    return run


register(Provider("gmail", "Google Workspace mail", (), ("service_account_json",), {o.name: o for o in [
    Operation("purge_message", "message", "Purge a message from mailboxes", _gmail("trash"), undo="restore_message",
              note="Every copy moves to the trash (Gmail empties it after 30 days)."),
    Operation("restore_message", "message", "Restore a purged message", _gmail("untrash")),
]}))
