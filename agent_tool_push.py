"""
Push travel documents to the Agent Tool (agent.momira.travel).

After uploading a voucher/itinerary PDF to R2 (or generating one), call
`push_travel_document()` to register it in the agent portal so the agency
can see and download it from their dashboard.

Requires:
  AGENT_TOOL_URL      — base URL, e.g. "https://agent.momira.travel"
  AGENT_TOOL_API_KEY  — shared secret (same as INTERNAL_API_KEY on the agent tool)

Both are read from environment variables (or .env via python-dotenv).
"""
from __future__ import annotations

import os
from typing import Optional

import requests
from dotenv import load_dotenv

load_dotenv()

MODULE_BUILD = "2026-12-23-agent-tool-push"

_BASE_URL = os.getenv("AGENT_TOOL_URL", "https://agent.momira.travel")
_API_KEY = os.getenv("AGENT_TOOL_API_KEY", "")
_TIMEOUT = 30


def push_travel_document(
    tc_booking_ref: str,
    filename: str,
    *,
    r2_url: Optional[str] = None,
    file_base64: Optional[str] = None,
    doc_type: str = "voucher",
    package_title: Optional[str] = None,
    customer_name: Optional[str] = None,
    departure_date: Optional[str] = None,
    return_date: Optional[str] = None,
    file_size: Optional[int] = None,
) -> dict:
    """Register a travel document in the agent portal.

    Either `r2_url` (public Cloudflare R2 URL) or `file_base64`
    (base64-encoded PDF bytes) must be provided.

    Returns the JSON response from the agent tool on success.
    Raises requests.HTTPError on failure.
    """
    if not _API_KEY:
        raise RuntimeError(
            "AGENT_TOOL_API_KEY is not set — cannot push travel documents. "
            "Set it in .env or as an environment variable."
        )

    payload = {
        "tc_booking_ref": tc_booking_ref,
        "filename": filename,
        "doc_type": doc_type,
    }
    if r2_url:
        payload["r2_url"] = r2_url
    if file_base64:
        payload["file_base64"] = file_base64
    if package_title:
        payload["package_title"] = package_title
    if customer_name:
        payload["customer_name"] = customer_name
    if departure_date:
        payload["departure_date"] = departure_date
    if return_date:
        payload["return_date"] = return_date
    if file_size is not None:
        payload["file_size"] = file_size

    resp = requests.post(
        f"{_BASE_URL.rstrip('/')}/internal/travel-documents",
        json=payload,
        headers={"X-Internal-Key": _API_KEY},
        timeout=_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def push_document_from_file(
    tc_booking_ref: str,
    file_path: str,
    *,
    doc_type: str = "voucher",
    package_title: Optional[str] = None,
    customer_name: Optional[str] = None,
    departure_date: Optional[str] = None,
    return_date: Optional[str] = None,
) -> dict:
    """Read a local PDF file and push it as base64 to the agent portal."""
    import base64

    with open(file_path, "rb") as f:
        raw = f.read()

    return push_travel_document(
        tc_booking_ref=tc_booking_ref,
        filename=os.path.basename(file_path),
        file_base64=base64.b64encode(raw).decode("ascii"),
        doc_type=doc_type,
        package_title=package_title,
        customer_name=customer_name,
        departure_date=departure_date,
        return_date=return_date,
        file_size=len(raw),
    )
