from __future__ import annotations

import pytest
from conftest import UK_MARKETPLACE_ID

ORDER = "123-1234567-1234567"
OPTIONS = f"/messaging/v1/orders/{ORDER}"
ATTRIBUTES = f"{OPTIONS}/attributes"
QUESTION = f"{OPTIONS}/messages/confirmOrderDetails"
ASK = {"order_id": ORDER, "message": "Which colour would you like: blue or red?"}


def _actions(*names):
    links = [
        {"href": f"{OPTIONS}/messages/{name}?marketplaceIds=X", "name": name} for name in names
    ]
    return {"_links": {"self": {"href": OPTIONS}, "actions": links}, "_embedded": {"actions": []}}


def test_options_say_whether_a_question_is_allowed_and_the_language(amazon, run):
    amazon.reply("GET", OPTIONS, _actions("confirmOrderDetails", "unexpectedProblem"))
    amazon.reply("GET", ATTRIBUTES, {"buyer": {"locale": "en-GB"}})
    response = run("get_order_message_options", {"order_id": ORDER})
    assert response["ok"] is True, response
    assert response["result"] == {
        "order_id": ORDER,
        "can_ask_about_order": True,
        "message_types": ["confirmOrderDetails", "unexpectedProblem"],
        "buyer_locale": "en-GB",
    }
    assert [request.query for request in amazon.requests] == [
        {"marketplaceIds": UK_MARKETPLACE_ID},
        {"marketplaceIds": UK_MARKETPLACE_ID},
    ]


@pytest.mark.parametrize("names", [(), ("unexpectedProblem",)], ids=["none", "another-type"])
def test_options_say_when_a_question_is_not_allowed(amazon, run, names):
    amazon.reply("GET", OPTIONS, _actions(*names))
    amazon.reply("GET", ATTRIBUTES, {})
    result = run("get_order_message_options", {"order_id": ORDER})["result"]
    assert result["can_ask_about_order"] is False
    assert result["buyer_locale"] is None


def test_an_unreadable_options_answer_is_not_a_refusal(amazon, run):
    amazon.reply("GET", OPTIONS, {})
    response = run("get_order_message_options", {"order_id": ORDER})
    assert response["error_code"] == "invalid_json_response"


def test_question_sends_exactly_the_text(amazon, run):
    amazon.reply("POST", QUESTION, {}, status=201)
    response = run("ask_buyer_about_order", {**ASK, "message": f"  {ASK['message']}\n"})
    assert response["ok"] is True, response
    assert response["result"]["sent"] is True
    assert response["result"]["external_effect_status"] == "succeeded"
    (request,) = amazon.requests
    assert request.body == {"text": ASK["message"]}
    assert request.query == {"marketplaceIds": UK_MARKETPLACE_ID}


@pytest.mark.parametrize(
    "message",
    ["   ", "<b>Which colour?</b>", "Write to shop@example.com", "x" * 2001],
    ids=["blank", "html", "email", "too-long"],
)
def test_text_amazon_forbids_is_refused_before_sending(amazon, run, message):
    response = run("ask_buyer_about_order", {**ASK, "message": message})
    assert response["error_code"] == "invalid_payload"
    assert amazon.requests == []


def test_ordinary_punctuation_is_not_mistaken_for_html_or_email(amazon, run):
    amazon.reply("POST", QUESTION, {}, status=201)
    message = "Is the size < 10 cm or > 10 cm? 2 pcs @ 5.00 each <3"
    assert run("ask_buyer_about_order", {**ASK, "message": message})["ok"] is True
    assert amazon.requests[0].body == {"text": message}


def test_question_in_a_test_run_sends_nothing(amazon, run):
    response = run("ask_buyer_about_order", ASK, test_mode=True)
    assert response["result"]["external_effect_status"] == "suppressed"
    assert amazon.requests == []


def test_question_needs_an_external_effect_id(amazon, run):
    response = run("ask_buyer_about_order", ASK, effect_id=None)
    assert response["error_code"] == "missing_idempotency_key"
    assert amazon.requests == []


def test_a_server_error_is_unknown_and_the_buyer_is_not_messaged_twice(amazon, run):
    amazon.reply("POST", QUESTION, {"errors": [{"code": "InternalFailure"}]}, status=503)
    response = run("ask_buyer_about_order", ASK)
    assert response["error_code"] == "outcome_unknown"
    assert response["retryable"] is False
    assert response["result"]["check"]["ids"] == {"order_id": ORDER}
    assert len(amazon.requests) == 1


def test_a_missing_role_is_reported_as_access_denied(amazon, run):
    amazon.reply("POST", QUESTION, {"errors": [{"code": "Unauthorized"}]}, status=403)
    response = run("ask_buyer_about_order", ASK)
    assert response["error_code"] == "access_denied"
    assert response["definitely_no_external_effect"] is True
