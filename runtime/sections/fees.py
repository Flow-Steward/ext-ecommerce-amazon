"""Amazon's fee estimate for one offer, before its price is set.

``estimate_fees_for_sku`` and ``estimate_fees_for_asin`` are Product Fees v0. Both
only read: the price is a question to Amazon, nothing on the listing changes.

* Amazon answers HTTP 200 also when it could not estimate, with the failure in
  ``Status``. That is an error here, never an estimate without fees: a workflow
  must not read a missing fee as zero.
* ``price_minus_fees`` is the one amount calculated here, from the price and
  shipping sent and Amazon's total, and only when all are in one currency. It is
  not profit: VAT on the price, postage and the cost of the goods are not in it.
  Amazon does not document whether the total includes tax on the fees, so each
  fee's own tax is returned as Amazon sent it.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import uuid4

from .. import errors, listings_core
from ..errors import ExtensionError
from ..listings_core import ASIN_INPUT, SKU_INPUT
from ..registry import (
    ARRAY_OF_OBJECTS,
    CONNECTION_REF,
    MONEY,
    NULLABLE_TEXT,
    OBJECT,
    TEXT,
    Context,
    Operation,
    enum,
    out,
    text,
)
from ..values import as_list, dig, money
from .pricing import marketplace_currency, price_number

SKU_FEES_PATH = "/products/fees/v0/listings/{SellerSKU}/feesEstimate"
ASIN_FEES_PATH = "/products/fees/v0/items/{Asin}/feesEstimate"

FULFILLED_BY = ("Amazon", "Merchant")


def _fee(raw: Any) -> dict[str, Any]:
    return {
        "fee_type": dig(raw, "FeeType"),
        "amount": money(dig(raw, "FeeAmount")),
        "promotion": money(dig(raw, "FeePromotion")),
        "tax": money(dig(raw, "TaxAmount")),
        "final_fee": money(dig(raw, "FinalFee")),
    }


def _fee_with_parts(raw: Any) -> dict[str, Any]:
    parts = [_fee(item) for item in as_list(dig(raw, "IncludedFeeDetailList"))]
    return _fee(raw) | {"included_fees": parts}


def _estimate_result(body: Any) -> tuple[dict[str, Any], dict[str, str]]:
    """The raw result and its total, or the failure Amazon put into a 200 answer."""
    result = dig(body, "payload", "FeesEstimateResult")
    status = dig(result, "Status")
    if status == "ClientError":
        raise ExtensionError(
            errors.UPSTREAM_VALIDATION_FAILED,
            "Amazon could not estimate fees for this item; check the SKU or ASIN, that it exists in "
            "the connection's marketplace, and the price",
            failure_class="provider",
            retryable=False,
        )
    if status == "ServiceError":
        raise ExtensionError(
            errors.UPSTREAM_FAILURE,
            "Amazon's fee estimate is temporarily unavailable",
            failure_class="provider",
            retryable=True,
        )
    total = money(dig(result, "FeesEstimate", "TotalFeesEstimate"))
    if status != "Success" or total is None:
        raise ExtensionError(
            errors.INVALID_JSON_RESPONSE, "Amazon returned no fee total for this item"
        )
    return result, total


def _estimate(context: Context, path_template: str, path: dict[str, str]) -> dict[str, Any]:
    data = context.input
    currency = marketplace_currency(context)
    price = {"amount": data["price"], "currency_code": currency}
    prices = {
        "ListingPrice": {"CurrencyCode": currency, "Amount": price_number(data["price"], "price")}
    }
    shipping = None
    if data.get("shipping_price") is not None:
        shipping = {"amount": data["shipping_price"], "currency_code": currency}
        prices["Shipping"] = {
            "CurrencyCode": currency,
            "Amount": price_number(data["shipping_price"], "shipping_price", allow_zero=True),
        }
    response = context.transport.call(
        "POST",
        path_template,
        path=path,
        body={
            "FeesEstimateRequest": {
                "MarketplaceId": context.connection.marketplace_id,
                "IsAmazonFulfilled": data["fulfilled_by"] == "Amazon",
                "PriceToEstimateFees": prices,
                "Identifier": uuid4().hex,
            }
        },
        mutating=False,
        purpose="Amazon fee estimate",
    )
    result, total = _estimate_result(response.body)
    remaining = None
    if total["currency_code"] == currency:
        received = Decimal(price["amount"]) + Decimal(shipping["amount"] if shipping else 0)
        remaining = {
            "amount": format(received - Decimal(total["amount"]), "f"),
            "currency_code": currency,
        }
    return {
        "price": price,
        "shipping_price": shipping,
        "fulfilled_by": data["fulfilled_by"],
        "total_fees": total,
        "price_minus_fees": remaining,
        "fees": [
            _fee_with_parts(item) for item in as_list(dig(result, "FeesEstimate", "FeeDetailList"))
        ],
        "estimated_at": dig(result, "FeesEstimate", "TimeOfFeesEstimation"),
        "amazon": result,
    }


def _estimate_fees_for_sku(context: Context) -> dict[str, Any]:
    return _estimate(context, SKU_FEES_PATH, {"SellerSKU": str(context.input["sku"])})


def _estimate_fees_for_asin(context: Context) -> dict[str, Any]:
    return _estimate(context, ASIN_FEES_PATH, {"Asin": listings_core.asin(context.input["asin"])})


# -- rows -----------------------------------------------------------------------

_PRICE_INPUTS = {
    "price": text(
        "Price",
        'The item price to estimate fees for, as a decimal string in the marketplace currency, for example "19.99". '
        "It does not have to be the current price, and the listing is not changed.",
        max_length=24,
    ),
    "fulfilled_by": enum(
        "Fulfilled by",
        "Amazon (FBA) adds Amazon's fulfillment fees; Merchant (FBM) means you ship the order.",
        FULFILLED_BY,
    ),
    "shipping_price": text(
        "Shipping price",
        'What the buyer pays for shipping, as a decimal string, for example "3.50". Leave empty for free shipping.',
        max_length=24,
    ),
}
_NOTE = (
    " Returns the total, each fee, and price_minus_fees: the price plus shipping minus Amazon's total. "
    "That is not profit: VAT, your postage and the cost of the goods are not deducted. "
    "An estimate, not a guarantee; nothing on Amazon is changed."
)
_OUTPUTS = (
    out("price", MONEY),
    out("shipping_price", MONEY),
    out("fulfilled_by", TEXT),
    out("total_fees", MONEY),
    out("price_minus_fees", MONEY),
    out("fees", ARRAY_OF_OBJECTS),
    out("estimated_at", NULLABLE_TEXT),
    out("amazon", OBJECT),
)
#: Amazon accepts either role; every connection already needs Product Listing.
_ROLES = ("Product Listing or Pricing",)

OPERATIONS: tuple[Operation, ...] = (
    Operation(
        operation_id="estimate_fees_for_sku",
        display_name="Estimate fees for my SKU",
        description=(
            "Asks Amazon what it would charge for one of the seller's SKUs at a given price in the "
            "connection's marketplace. Amazon uses the item's real measurements once stock has been sent to it."
            + _NOTE
        ),
        section="pricing",
        properties={"connection_ref": CONNECTION_REF, "sku": SKU_INPUT, **_PRICE_INPUTS},
        required=("connection_ref", "sku", "price", "fulfilled_by"),
        outputs=_OUTPUTS,
        handler=_estimate_fees_for_sku,
        amazon_calls=("Product Fees v0 getMyFeesEstimateForSKU",),
        roles=_ROLES,
    ),
    Operation(
        operation_id="estimate_fees_for_asin",
        display_name="Estimate fees for an ASIN",
        description=(
            "Asks Amazon what it would charge for any ASIN at a given price in the connection's marketplace, "
            "also before you list it. Amazon uses the catalog measurements, which can differ from the real item."
            + _NOTE
        ),
        section="pricing",
        properties={"connection_ref": CONNECTION_REF, "asin": ASIN_INPUT, **_PRICE_INPUTS},
        required=("connection_ref", "asin", "price", "fulfilled_by"),
        outputs=_OUTPUTS,
        handler=_estimate_fees_for_asin,
        amazon_calls=("Product Fees v0 getMyFeesEstimateForASIN",),
        roles=_ROLES,
    ),
)
