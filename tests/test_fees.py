from __future__ import annotations

import pytest
from conftest import SELLER_ID, UK_MARKETPLACE_ID

SKU_PATH = "/products/fees/v0/listings/SKU-1/feesEstimate"
ASIN_PATH = "/products/fees/v0/items/B000TEST01/feesEstimate"
INPUT = {"sku": "SKU-1", "price": "19.99", "fulfilled_by": "Amazon"}


def _gbp(amount):
    return {"CurrencyCode": "GBP", "Amount": amount}


def _answer(status="Success", *, total=_gbp(5.49), fees=None):
    return {
        "payload": {
            "FeesEstimateResult": {
                "Status": status,
                "FeesEstimateIdentifier": {
                    "MarketplaceId": UK_MARKETPLACE_ID,
                    "SellerId": SELLER_ID,
                    "IdType": "SellerSKU",
                    "IdValue": "SKU-1",
                },
                "FeesEstimate": {
                    "TimeOfFeesEstimation": "2026-12-15T12:00:00Z",
                    "TotalFeesEstimate": total,
                    "FeeDetailList": fees or [],
                },
                "Error": {"Type": "", "Code": "", "Message": "", "Detail": []},
            }
        }
    }


def test_sku_estimate_returns_every_fee_and_what_is_left(amazon, run):
    fees = [
        {
            "FeeType": "ReferralFee",
            "FeeAmount": _gbp(3.06),
            "FeePromotion": _gbp(0),
            "FinalFee": _gbp(3.06),
        },
        {
            "FeeType": "FBAFees",
            "FeeAmount": _gbp(2.43),
            "TaxAmount": _gbp(0.4),
            "FinalFee": _gbp(2.43),
            "IncludedFeeDetailList": [
                {
                    "FeeType": "FBAPickAndPack",
                    "FeeAmount": _gbp(2.43),
                    "FinalFee": _gbp(2.43),
                }
            ],
        },
    ]
    amazon.reply("POST", SKU_PATH, _answer(fees=fees))
    response = run("estimate_fees_for_sku", {**INPUT, "shipping_price": "3.50"})
    assert response["ok"] is True, response
    result = response["result"]
    assert result["total_fees"] == {"amount": "5.49", "currency_code": "GBP"}
    assert result["price_minus_fees"] == {"amount": "18.00", "currency_code": "GBP"}
    referral, fba = result["fees"]
    assert referral["fee_type"] == "ReferralFee"
    assert referral["final_fee"] == {"amount": "3.06", "currency_code": "GBP"}
    assert referral["tax"] is None
    assert referral["included_fees"] == []
    assert fba["tax"] == {"amount": "0.4", "currency_code": "GBP"}
    assert fba["included_fees"][0]["fee_type"] == "FBAPickAndPack"
    assert result["estimated_at"] == "2026-12-15T12:00:00Z"

    (request,) = amazon.requests
    estimate = request.body["FeesEstimateRequest"]
    assert estimate.pop("Identifier")
    assert estimate == {
        "MarketplaceId": UK_MARKETPLACE_ID,
        "IsAmazonFulfilled": True,
        "PriceToEstimateFees": {"ListingPrice": _gbp(19.99), "Shipping": _gbp(3.5)},
    }


def test_asin_estimate_for_a_merchant_offer_without_shipping(amazon, run):
    amazon.reply("POST", ASIN_PATH, _answer(total=_gbp(3)))
    response = run(
        "estimate_fees_for_asin",
        {"asin": "B000TEST01", "price": "20", "fulfilled_by": "Merchant"},
    )
    assert response["ok"] is True, response
    assert response["result"]["shipping_price"] is None
    assert response["result"]["price_minus_fees"] == {"amount": "17", "currency_code": "GBP"}
    estimate = amazon.requests[0].body["FeesEstimateRequest"]
    assert estimate["IsAmazonFulfilled"] is False
    assert estimate["PriceToEstimateFees"] == {"ListingPrice": _gbp(20)}


def test_free_shipping_may_be_written_as_zero(amazon, run):
    amazon.reply("POST", SKU_PATH, _answer())
    response = run("estimate_fees_for_sku", {**INPUT, "shipping_price": "0"})
    assert response["result"]["price_minus_fees"]["amount"] == "14.50"
    prices = amazon.requests[0].body["FeesEstimateRequest"]["PriceToEstimateFees"]
    assert prices["Shipping"] == _gbp(0)


def test_fees_above_the_price_leave_a_negative_amount(amazon, run):
    amazon.reply("POST", SKU_PATH, _answer())
    response = run("estimate_fees_for_sku", {**INPUT, "price": "1.00"})
    assert response["result"]["price_minus_fees"]["amount"] == "-4.49"


def test_a_total_in_another_currency_is_not_subtracted(amazon, run):
    amazon.reply("POST", SKU_PATH, _answer(total={"CurrencyCode": "USD", "Amount": 3}))
    result = run("estimate_fees_for_sku", INPUT)["result"]
    assert result["total_fees"] == {"amount": "3", "currency_code": "USD"}
    assert result["price_minus_fees"] is None


@pytest.mark.parametrize(
    ("answer", "code", "retryable"),
    [
        (_answer("ClientError", total=None), "upstream_validation_failed", False),
        (_answer("ServiceError", total=None), "upstream_failure", True),
        (_answer(total=None), "invalid_json_response", None),
        ({}, "invalid_json_response", None),
    ],
    ids=["client-error", "service-error", "no-total", "empty"],
)
def test_a_missing_estimate_is_an_error_and_never_a_zero_fee(amazon, run, answer, code, retryable):
    amazon.reply("POST", SKU_PATH, answer)
    response = run("estimate_fees_for_sku", INPUT)
    assert response["ok"] is False
    assert response["error_code"] == code
    assert response.get("retryable") is retryable


@pytest.mark.parametrize(
    "change",
    [
        {"price": "0"},
        {"price": "-1"},
        {"price": "19,99"},
        {"shipping_price": "-1"},
        {"fulfilled_by": "FBA"},
    ],
    ids=str,
)
def test_invalid_input_is_refused_before_amazon_is_called(amazon, run, change):
    assert run("estimate_fees_for_sku", {**INPUT, **change})["error_code"] == "invalid_payload"
    assert amazon.requests == []


def test_an_estimate_still_runs_in_a_test_run(amazon, run):
    amazon.reply("POST", SKU_PATH, _answer())
    response = run("estimate_fees_for_sku", INPUT, test_mode=True)
    assert response["result"]["total_fees"]["amount"] == "5.49"
