"""Questions to the buyer about one order, through Messaging v1.

Amazon's Messaging API only sends, and only about an order: there is no operation
that reads what a buyer wrote. The buyer's answer arrives in Seller Central and in
the seller's mailbox, so no result here claims to carry it.

* ``get_order_message_options`` asks Amazon which message types it allows for the
  order now, and which language the buyer reads. Both are needed before a text is
  written, and neither sends anything.
* ``ask_buyer_about_order`` sends one ``confirmOrderDetails`` message: a question
  needed to complete an order before it ships.

Amazon refuses HTML and e-mail addresses in the text; both are refused here before
anything is sent. Links and the language are the workflow's responsibility.
Amazon has no idempotency key and no way to read sent messages back, so an unknown
outcome can only be checked by a person in Seller Central.
"""

from __future__ import annotations

import re
from typing import Any

from .. import errors
from ..errors import ExtensionError
from ..registry import (
    BOOLEAN,
    CONNECTION_REF,
    NULLABLE_TEXT,
    TEXT,
    Context,
    Operation,
    out,
    text,
)
from ..values import dig
from .shipping import ORDER_ID_INPUT

OPTIONS_PATH = "/messaging/v1/orders/{amazonOrderId}"
ATTRIBUTES_PATH = "/messaging/v1/orders/{amazonOrderId}/attributes"
ORDER_QUESTION = "confirmOrderDetails"
ORDER_QUESTION_PATH = f"/messaging/v1/orders/{{amazonOrderId}}/messages/{ORDER_QUESTION}"

MAX_MESSAGE_LENGTH = 2000

_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^<>]*>")
_EMAIL_RE = re.compile(r"[^\s@<>]+@[^\s@<>]+\.[A-Za-z]{2,}")


def _call(context: Context, method: str, path_template: str, **options: Any) -> Any:
    return context.transport.call(
        method,
        path_template,
        path={"amazonOrderId": str(context.input["order_id"])},
        query={"marketplaceIds": [context.connection.marketplace_id]},
        **options,
    ).body


def _get_order_message_options(context: Context) -> dict[str, Any]:
    purpose = "Amazon order message options"
    actions = dig(
        _call(context, "GET", OPTIONS_PATH, mutating=False, purpose=purpose), "_links", "actions"
    )
    if not isinstance(actions, list):
        # An unreadable answer is not "nothing is allowed".
        raise ExtensionError(
            errors.INVALID_JSON_RESPONSE, "Amazon did not say which messages this order allows"
        )
    names = [name for action in actions if isinstance(name := dig(action, "name"), str)]
    attributes = _call(context, "GET", ATTRIBUTES_PATH, mutating=False, purpose=purpose)
    return {
        "order_id": context.input["order_id"],
        "can_ask_about_order": ORDER_QUESTION in names,
        "message_types": names,
        "buyer_locale": dig(attributes, "buyer", "locale"),
    }


def _message(value: str) -> str:
    message = value.strip()
    if not message:
        raise ExtensionError(errors.INVALID_PAYLOAD, "input.message must not be empty")
    if _HTML_TAG_RE.search(message):
        raise ExtensionError(
            errors.INVALID_PAYLOAD, "input.message must be plain text: Amazon does not allow HTML"
        )
    if _EMAIL_RE.search(message):
        raise ExtensionError(
            errors.INVALID_PAYLOAD,
            "input.message must not contain an e-mail address: Amazon does not allow it",
        )
    return message


def _ask_buyer_about_order(context: Context) -> dict[str, Any]:
    _call(
        context,
        "POST",
        ORDER_QUESTION_PATH,
        body={"text": _message(context.input["message"])},
        mutating=True,
        purpose="Amazon order question to the buyer",
    )
    return {"order_id": context.input["order_id"], "sent": True}


# -- rows -----------------------------------------------------------------------

_ROLES = ("Buyer Communication",)

OPERATIONS: tuple[Operation, ...] = (
    Operation(
        operation_id="get_order_message_options",
        display_name="Check if I can message the buyer",
        description=(
            "Asks Amazon whether the seller may send the buyer a question about this order now "
            "(can_ask_about_order), which other message types it allows, and the buyer's language "
            "(buyer_locale, for example en-GB). Sends nothing. Use it before Ask the buyer about an order."
        ),
        section="messages",
        properties={"connection_ref": CONNECTION_REF, "order_id": ORDER_ID_INPUT},
        required=("connection_ref", "order_id"),
        outputs=(
            out("order_id", TEXT),
            out("can_ask_about_order", BOOLEAN),
            out("message_types", {"type": "array", "items": {"type": "string"}}),
            out("buyer_locale", NULLABLE_TEXT),
        ),
        handler=_get_order_message_options,
        amazon_calls=("Messaging v1 getMessagingActionsForOrder", "Messaging v1 GetAttributes"),
        roles=_ROLES,
    ),
    Operation(
        operation_id="ask_buyer_about_order",
        display_name="Ask the buyer about an order",
        description=(
            "Sends the buyer one message with a question you need answered before you ship the order. Amazon "
            "e-mails it to the buyer. Not for marketing, reviews or other topics. The answer is not returned "
            "here: Amazon delivers it to Seller Central and the seller's mailbox. After outcome_unknown, look in "
            "Seller Central before sending again, or the buyer may get the message twice."
        ),
        section="messages",
        properties={
            "connection_ref": CONNECTION_REF,
            "order_id": ORDER_ID_INPUT,
            "message": text(
                "Message",
                "Plain text in the buyer's language (see buyer_locale). No HTML or e-mail addresses; only links "
                "needed to complete the order.",
                max_length=MAX_MESSAGE_LENGTH,
            ),
        },
        required=("connection_ref", "order_id", "message"),
        outputs=(out("order_id", TEXT), out("sent", BOOLEAN)),
        handler=_ask_buyer_about_order,
        amazon_calls=("Messaging v1 createConfirmOrderDetails",),
        roles=_ROLES,
        kind="action",
        mutating=True,
        effect_kind="amazon_order_question",
    ),
)
