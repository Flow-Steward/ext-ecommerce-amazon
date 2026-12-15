"""Connection checks: the workflow-visible test and the platform's post-connect check.

Both make two reads in Production:

1. Sellers ``getMarketplaceParticipations`` — does the token work, and does the
   seller sell in the connection's marketplace?
2. Listings Items ``searchListingsItems`` for the connection's Seller ID with a
   page size of one — does the Seller ID belong to this token? The Seller ID is
   typed by a person, so it counts as confirmed only after Amazon answers this.

The Sandbox uses marketplace participations as a read-only connectivity probe.
Amazon returns a static sample, which can name a different marketplace.

A 403 is reported with the list of things to check, never as "role X is
missing": Amazon's answer does not say which of them is the cause.
"""

from __future__ import annotations

from typing import Any

from .. import errors
from ..connection import Connection
from ..errors import ExtensionError
from ..registry import (
    ARRAY_OF_OBJECTS,
    BOOLEAN,
    CONNECTION_REF,
    NULLABLE_OBJECT,
    NULLABLE_TEXT,
    TEXT,
    Context,
    Operation,
    out,
)
from ..values import as_list, dig

PARTICIPATIONS_PATH = "/sellers/v1/marketplaceParticipations"
LISTINGS_SEARCH_PATH = "/listings/2021-08-01/items/{sellerId}"
#: Core refuses a verified display name longer than this many UTF-8 bytes.
MAX_DISPLAY_NAME_BYTES = 512


def _check(
    name: str, status: str, *, error_code: str | None = None, message: str = ""
) -> dict[str, Any]:
    return {"check": name, "status": status, "error_code": error_code, "message": message}


def _participation(context: Context) -> tuple[dict[str, Any], dict[str, Any] | None]:
    check_name = "sandbox_api" if context.connection.is_sandbox else "marketplace_participation"
    try:
        response = context.transport.call(
            "GET", PARTICIPATIONS_PATH, mutating=False, purpose="Amazon marketplace participations"
        )
    except ExtensionError as exc:
        return _check(check_name, "failed", error_code=exc.code, message=exc.message), None
    payload = dig(response.body, "payload")
    if context.connection.is_sandbox:
        if isinstance(payload, list):
            return _check(
                check_name, "passed", message="Amazon Sandbox returned a test response."
            ), None
        return _check(
            check_name,
            "failed",
            error_code=errors.INVALID_JSON_RESPONSE,
            message="Amazon Sandbox did not return a marketplace participation response.",
        ), None
    for entry in as_list(payload):
        if dig(entry, "marketplace", "id") == context.connection.marketplace_id:
            participating = dig(entry, "participation", "isParticipating") is True
            status = "passed" if participating else "failed"
            message = (
                "" if participating else "The seller does not currently sell in this marketplace"
            )
            return _check("marketplace_participation", status, message=message), entry
    return (
        _check(
            "marketplace_participation",
            "failed",
            error_code=errors.INVALID_CONFIGURATION,
            message="The seller is not registered in the connection's marketplace",
        ),
        None,
    )


def _seller_check(context: Context) -> dict[str, Any]:
    try:
        context.transport.call(
            "GET",
            LISTINGS_SEARCH_PATH,
            path={"sellerId": context.connection.seller_id},
            query={"marketplaceIds": [context.connection.marketplace_id], "pageSize": 1},
            mutating=False,
            purpose="Amazon seller ID check",
        )
    except ExtensionError as exc:
        message = exc.message
        if exc.code in {errors.ACCESS_DENIED, errors.UPSTREAM_VALIDATION_FAILED, errors.NOT_FOUND}:
            message = (
                "Amazon did not accept this Seller ID for this token. Check the Seller ID "
                "(Seller Central > Settings > Account Info > Merchant Token) and that the "
                "application has the Product Listing (or Inventory and Order Tracking) role, "
                "which every connection needs for this check."
            )
        return _check("seller_id", "failed", error_code=exc.code, message=message)
    return _check("seller_id", "passed")


def _test_connection(context: Context) -> dict[str, Any]:
    participation_check, entry = _participation(context)
    if participation_check["error_code"] in {
        errors.AUTHENTICATION_FAILED,
        errors.REAUTHORIZATION_REQUIRED,
    }:
        raise ExtensionError(participation_check["error_code"], participation_check["message"])
    checks = [participation_check]
    seller_confirmed = False
    if not context.connection.is_sandbox:
        seller_check = _seller_check(context)
        checks.append(seller_check)
        seller_confirmed = seller_check["status"] == "passed"
    marketplace = context.connection.marketplace
    return {
        "ok": all(check["status"] == "passed" for check in checks),
        "seller_id": context.connection.seller_id,
        "seller_id_confirmed": seller_confirmed,
        "marketplace": marketplace.code,
        "marketplace_id": marketplace.marketplace_id,
        "region": marketplace.region,
        "store_name": dig(entry, "storeName"),
        "default_currency_code": dig(entry, "marketplace", "defaultCurrencyCode"),
        "checks": checks,
    }


def _post_connect(
    *,
    subject: str = "",
    health: str,
    error_code: str | None,
    safe_metadata: dict[str, Any] | None = None,
    verified_display_name: str | None = None,
) -> dict[str, Any]:
    """The platform's closed post-connect shape, every key present every time."""
    return {
        "subject": subject,
        "health": health,
        "error_code": error_code,
        "safe_metadata": safe_metadata,
        "verified_display_name": verified_display_name,
    }


LABEL_SEPARATOR = " · "


def _display_name(connection: Connection, store_name: Any = None) -> str:
    """Keep the environment visible at the start of the workflow picker label."""
    prefix = f"Amazon {connection.api_environment.capitalize()} {connection.marketplace.code}"
    seller_id = connection.seller_id
    fixed_name = LABEL_SEPARATOR.join((prefix, seller_id))
    store = store_name.strip() if isinstance(store_name, str) else ""
    if not store:
        return fixed_name
    # Keep the environment and seller ID intact within Core's UTF-8 byte limit.
    room = MAX_DISPLAY_NAME_BYTES - len((fixed_name + LABEL_SEPARATOR).encode("utf-8"))
    store = store.encode("utf-8")[: max(room, 0)].decode("utf-8", "ignore").strip()
    return LABEL_SEPARATOR.join((prefix, store, seller_id)) if store else fixed_name


def _verify_connection(context: Context) -> dict[str, Any]:
    """The post-connect check, in the platform's closed identity/health shape.

    Core accepts exactly these keys; ``error_code`` is null when ``health`` is
    ``ok`` and one of Core's codes otherwise.
    """
    participation_check, entry = _participation(context)
    code = participation_check["error_code"]
    if code in {errors.AUTHENTICATION_FAILED, errors.REAUTHORIZATION_REQUIRED}:
        return _post_connect(health="authorization_required", error_code="authorization_required")
    if code in {
        errors.TIMEOUT,
        errors.CONNECTION_FAILED,
        errors.UPSTREAM_FAILURE,
        errors.RATE_LIMITED,
    }:
        return _post_connect(health="needs_attention", error_code="provider_unavailable")
    if code == errors.ACCESS_DENIED:
        return _post_connect(health="needs_attention", error_code=errors.ACCESS_DENIED)
    connection = context.connection
    marketplace = connection.marketplace
    metadata = {
        "marketplace": marketplace.code,
        "region": marketplace.region,
        "api_environment": connection.api_environment,
    }
    if connection.is_sandbox:
        if participation_check["status"] != "passed":
            return _post_connect(
                health="needs_attention",
                error_code="malformed_response"
                if code == errors.INVALID_JSON_RESPONSE
                else "internal_failure",
            )
        return _post_connect(
            subject=connection.subject,
            health="ok",
            error_code=None,
            safe_metadata=metadata,
            verified_display_name=_display_name(connection),
        )
    seller_check = _seller_check(context)
    if seller_check["error_code"] == errors.ACCESS_DENIED:
        return _post_connect(health="needs_attention", error_code=errors.ACCESS_DENIED)
    if participation_check["status"] != "passed":
        metadata["problem"] = "marketplace_not_confirmed"
    elif seller_check["status"] != "passed":
        metadata["problem"] = "seller_id_not_confirmed"
    if "problem" in metadata:
        return _post_connect(
            health="needs_attention", error_code="internal_failure", safe_metadata=metadata
        )
    return _post_connect(
        subject=connection.subject,
        health="ok",
        error_code=None,
        safe_metadata=metadata,
        verified_display_name=_display_name(connection, dig(entry, "storeName")),
    )


_ROLES = (
    "Selling Partner Insights or Product Listing (getMarketplaceParticipations)",
    "Product Listing or Inventory and Order Tracking (searchListingsItems)",
)
_CALLS = (
    "Sellers v1 getMarketplaceParticipations",
    "Listings Items 2021-08-01 searchListingsItems",
)

OPERATIONS: tuple[Operation, ...] = (
    Operation(
        operation_id="test_connection",
        display_name="Test the connection",
        description=(
            "Checks the seller and marketplace in production. In Sandbox, checks that Amazon "
            "returns a test response."
        ),
        section="account",
        properties={"connection_ref": CONNECTION_REF},
        required=("connection_ref",),
        outputs=(
            out("ok", BOOLEAN),
            out("seller_id", TEXT),
            out("seller_id_confirmed", BOOLEAN),
            out("marketplace", TEXT),
            out("marketplace_id", TEXT),
            out("region", TEXT),
            out("store_name", NULLABLE_TEXT),
            out("default_currency_code", NULLABLE_TEXT),
            out("checks", ARRAY_OF_OBJECTS),
        ),
        handler=_test_connection,
        amazon_calls=_CALLS,
        roles=_ROLES,
        labels={"connection_ref": "Connection"},
    ),
    Operation(
        operation_id="verify_connection",
        display_name="Verify the connection",
        description=(
            "Verifies the production seller and marketplace or checks the Sandbox endpoint "
            "after a refresh token is imported."
        ),
        section="account",
        properties={},
        required=(),
        outputs=(
            out("subject", TEXT),
            out("health", TEXT),
            out("error_code", NULLABLE_TEXT),
            out("safe_metadata", NULLABLE_OBJECT),
            out("verified_display_name", NULLABLE_TEXT),
        ),
        handler=_verify_connection,
        amazon_calls=_CALLS,
        roles=_ROLES,
        workflow_visible=False,
    ),
)
