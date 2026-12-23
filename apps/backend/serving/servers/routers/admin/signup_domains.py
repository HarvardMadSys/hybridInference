"""Admin signup-domain allowlist endpoints."""

from __future__ import annotations

import re
from typing import Any

import asyncpg
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response

from serving.audit import AuditActor, AuditTarget
from serving.auth.signup_policy import invalidate_allowlist_cache
from serving.schemas_admin import (
    AddSignupAllowedDomainRequest,
    ListSignupAllowedDomainsResponse,
    RemoveSignupAllowedDomainRequest,
    SignupAllowedDomain,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    get_admin_audit_actor,
    get_admin_user_id,
    get_operational_store,
    verify_admin_access,
)
from serving.servers.routers.admin.reauthentication import confirm_administrator
from serving.utils.domain_names import ascii_domain

router = APIRouter(prefix="/admin")


def _entry_label(domain: str, is_wildcard: bool) -> str:
    """How an allowlist entry reads in a confirmation: ``*.example.com`` or ``example.com``."""
    return f"*.{domain}" if is_wildcard else domain


# Domain label charset; matches RFC-1035 LDH plus the dot separator. Each
# label must start and end with an alphanumeric character (no leading or
# trailing hyphens), with optional alphanumeric/hyphen characters in between.
# The TLD must be at least two alpha-only characters, or internationalized (xn--).
_DOMAIN_RE = re.compile(
    r"^([a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:[a-z]{2,}|xn--[a-z0-9-]*[a-z0-9])$"
)


def _normalize_signup_domain(raw: str) -> tuple[str, bool]:
    """Validate and normalize an admin-supplied signup domain entry.

    Strips whitespace, lowercases, peels a leading ``*.`` to flag wildcard
    intent, puts an internationalized domain in its ``xn--`` form, and enforces
    the LDH-plus-dot syntax. Raises ``HTTPException(400)`` on any validation
    failure.

    Returns ``(domain_without_prefix, is_wildcard)``.
    """
    cleaned = (raw or "").strip().lower()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Domain is required")

    is_wildcard = False
    if cleaned.startswith("*."):
        is_wildcard = True
        cleaned = cleaned[2:]

    if not cleaned:
        raise HTTPException(
            status_code=400,
            detail="Wildcard entry requires a suffix after '*.' (e.g. *.example.com).",
        )

    # Reject any remaining wildcard / sentinel chars or whitespace.
    for bad in ("*", "@", " ", "\t"):
        if bad in cleaned:
            raise HTTPException(
                status_code=400,
                detail="Domain must not contain '*', '@', or whitespace.",
            )

    cleaned = ascii_domain(cleaned)
    if not _DOMAIN_RE.match(cleaned):
        raise HTTPException(
            status_code=400,
            detail=(
                "Invalid domain format. Use e.g. 'example.com' or "
                "'*.example.com' (lowercase letters, digits, hyphens; "
                "TLD at least 2 letters)."
            ),
        )

    return cleaned, is_wildcard


def _signup_domain_to_schema(row: dict[str, Any]) -> SignupAllowedDomain:
    """Convert a store row to the response schema."""
    return SignupAllowedDomain(
        domain=row["domain"],
        is_wildcard=bool(row.get("is_wildcard")),
        created_at=row.get("created_at"),
        created_by=row.get("created_by"),
        created_by_email=row.get("created_by_email"),
    )


@router.get("/signup-domains", response_model=ListSignupAllowedDomainsResponse)
async def list_signup_allowed_domains_endpoint(
    _admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
) -> ListSignupAllowedDomainsResponse:
    """List all allowed signup domains.

    Empty list means all signups auto-approve. Otherwise only listed
    domains (exact match or ``*.suffix`` wildcard) auto-approve; everyone
    else lands in ``pending_approval``.

    Requires: Admin authentication (JWT or ADMIN_TOKEN)
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")
    rows = await op_store.list_signup_allowed_domains()
    return ListSignupAllowedDomainsResponse(domains=[_signup_domain_to_schema(r) for r in rows])


@router.post(
    "/signup-domains",
    response_model=SignupAllowedDomain,
    status_code=201,
)
async def add_signup_allowed_domain_endpoint(
    request: Request,
    payload: AddSignupAllowedDomainRequest,
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> SignupAllowedDomain:
    """Add a domain (or ``*.subdomain`` wildcard) to the signup allowlist.

    Validation: strip + lowercase, ``*.`` prefix flips ``is_wildcard``,
    remainder must be a domain name (each label must start and end with an
    alphanumeric character). An internationalized one is stored in its
    ``xn--`` form, whichever form it was sent in.

    Returns 409 if the (domain, is_wildcard) composite key already exists.

    The allowlist decides which sign-ups are approved without an
    administrator, so the signed-in administrator confirms the change
    (:func:`confirm_administrator`, ``password`` or a recent authenticator
    code); ``ADMIN_TOKEN`` cannot. An invalid domain is refused first, so it
    spends no sign-in attempt.

    Requires: a signed-in administrator who confirms.
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    domain, is_wildcard = _normalize_signup_domain(payload.domain)
    await confirm_administrator(
        request,
        op_store,
        payload.password,
        action=f"Adding {_entry_label(domain, is_wildcard)} to the sign-up allowlist",
    )

    # The signed-in admin's account id, from verify_admin_access. None for
    # ADMIN_TOKEN, which has no users row. (``admin_id`` is no key to look the
    # account up by: it is a login name for an admin without an email.)
    created_by = get_admin_user_id(request)

    # Translate dup-key violations to 409. We rely solely on asyncpg's typed
    # UniqueViolationError so unrelated DB errors (FK violations, syntax
    # errors that happen to mention the word "constraint", etc.) surface
    # as 500 instead of being silently masked as duplicates.
    try:
        row = await op_store.add_signup_allowed_domain(
            domain=domain,
            is_wildcard=is_wildcard,
            created_by=created_by,
        )
    except asyncpg.UniqueViolationError as exc:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Domain '{domain}' "
                f"({'wildcard' if is_wildcard else 'exact'}) is already on the allowlist."
            ),
        ) from exc

    invalidate_allowlist_cache()

    await log_admin_action(
        op_store,
        action="signup_domain.add",
        details={"domain": domain, "is_wildcard": is_wildcard},
        actor=actor,
        target=AuditTarget("signup_domain", f"*.{domain}" if is_wildcard else domain),
    )

    return _signup_domain_to_schema(row)


@router.delete("/signup-domains/{domain}", status_code=204)
async def remove_signup_allowed_domain_endpoint(
    request: Request,
    domain: str,
    wildcard: bool = Query(False, description="True iff removing a *.suffix entry"),
    payload: RemoveSignupAllowedDomainRequest | None = Body(None),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
) -> Response:
    """Remove a domain from the signup allowlist.

    The ``wildcard`` query param disambiguates the composite key: an
    entry added as ``example.com`` (exact) and ``*.example.com``
    (wildcard) coexist as two rows. Pass ``wildcard=true`` to delete
    the wildcard row, ``wildcard=false`` (default) for the exact row.

    Returns 204 on success, 404 if the row doesn't exist.

    Removing the last entry approves every sign-up again, so the signed-in
    administrator confirms a removal as an addition (``password`` in the
    optional JSON body, or a recent authenticator code); ``ADMIN_TOKEN``
    cannot. An entry that is not on the allowlist is refused first, so it
    spends no sign-in attempt.

    Requires: a signed-in administrator who confirms.
    """
    if not op_store:
        raise HTTPException(500, "Database not configured")

    normalized = ascii_domain((domain or "").strip().lower())
    if not normalized:
        raise HTTPException(status_code=400, detail="Domain is required")

    listed = await op_store.list_signup_allowed_domains()
    if not any(
        (row.get("domain") or "").lower() == normalized
        and bool(row.get("is_wildcard")) == bool(wildcard)
        for row in listed
    ):
        raise HTTPException(
            status_code=404,
            detail=(
                f"Domain '{normalized}' "
                f"({'wildcard' if wildcard else 'exact'}) is not on the allowlist."
            ),
        )
    await confirm_administrator(
        request,
        op_store,
        payload.password if payload is not None else None,
        action=f"Removing {_entry_label(normalized, bool(wildcard))} from the sign-up allowlist",
    )

    removed = await op_store.remove_signup_allowed_domain(
        domain=normalized,
        is_wildcard=bool(wildcard),
    )
    if not removed:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Domain '{normalized}' "
                f"({'wildcard' if wildcard else 'exact'}) is not on the allowlist."
            ),
        )

    invalidate_allowlist_cache()

    await log_admin_action(
        op_store,
        action="signup_domain.remove",
        details={"domain": normalized, "is_wildcard": bool(wildcard)},
        actor=actor,
        target=AuditTarget("signup_domain", f"*.{normalized}" if wildcard else normalized),
    )

    return Response(status_code=204)
