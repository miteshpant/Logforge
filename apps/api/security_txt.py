"""RFC 9116 security.txt (SECURITY.md): how to report a vulnerability. Served by
the API at /.well-known/security.txt; the UIs serve the same file."""

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter
from fastapi.responses import PlainTextResponse

router = APIRouter(tags=["Health"])

REPO = "https://github.com/miteshpant/logforge"


def text(now: datetime = None) -> str:
    # Expires is required; a year ahead, recomputed on every request so a
    # long-running deployment never serves an expired file.
    expires = ((now or datetime.now(timezone.utc)) + timedelta(days=365)).strftime("%Y-%m-%dT00:00:00Z")
    return (f"Contact: {REPO}/security/advisories/new\n"
            f"Expires: {expires}\n"
            f"Policy: {REPO}/blob/main/SECURITY.md\n"
            "Preferred-Languages: en\n"
            f"Canonical: {REPO}/blob/main/SECURITY.md\n")


@router.get("/.well-known/security.txt", response_class=PlainTextResponse, include_in_schema=False)
async def security_txt() -> str:
    return text()
