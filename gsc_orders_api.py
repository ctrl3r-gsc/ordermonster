"""Private OrderMonster order service for GSC World."""

import hmac
import logging
import os
import re

from aiohttp import web
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from db.session import SessionLocal
from services.gsc_orders import (CreateOrder, EditOrder, OrderProblem, Preview, RecordPayment, apply_order_command,
                                 get_editor_order, preview_order)

ACTOR = re.compile(r"[a-z0-9._-]{1,48}")
HEADERS = {"Cache-Control": "no-store"}
TOKEN = web.AppKey("token", str)
SESSION = web.AppKey("session")
logger = logging.getLogger(__name__)


def reply(payload, status=200):
    return web.json_response(payload, status=status, headers=HEADERS)


async def handle(request):
    auth = request.headers.get("Authorization", "")
    actor = request.headers.get("X-GSC-Actor", "")
    if not hmac.compare_digest(auth.encode(), ("Bearer " + request.app[TOKEN]).encode()) or not ACTOR.fullmatch(actor):
        return reply({"detail": "Unauthorized"}, 401)
    operation = request.match_info.route.name
    order_id = int(request.match_info["id"]) if "id" in request.match_info else None
    if order_id is not None and not 0 < order_id < 2**31:
        return reply({"detail": "Order not found."}, 404)
    try:
        if operation == "preview":
            command = Preview.model_validate(await request.json())
        elif operation == "create":
            command = CreateOrder.model_validate(await request.json())
        elif operation == "edit":
            command = EditOrder.model_validate(await request.json())
        elif operation == "payment":
            command = RecordPayment.model_validate(await request.json())
        async with request.app[SESSION]() as session:
            async with session.begin():
                if operation == "preview":
                    result = await preview_order(session, command.text)
                elif operation == "read":
                    result = await get_editor_order(session, order_id)
                else:
                    result = await apply_order_command(session, actor, command, order_id)
        return reply(result, 201 if operation == "create" else 200)
    except (ValidationError, ValueError):
        return reply({"detail": "Check the shop, products, quantities and prices in the draft."}, 422)
    except OrderProblem as error:
        return reply({"detail": str(error)}, error.status)
    except SQLAlchemyError as error:
        logger.warning("Order command database error (%s, %s)", type(error).__name__,
                       getattr(getattr(error, "orig", None), "sqlstate", None))
        return reply({"detail": "Orders are temporarily unavailable. Retry the same save."}, 503)


def create_app(token=None, session_factory=SessionLocal):
    token = os.getenv("ORDER_COMMAND_TOKEN", "") if token is None else token
    if len(token) < 32:
        raise RuntimeError("ORDER_COMMAND_TOKEN must contain at least 32 characters")
    app = web.Application(client_max_size=32768)
    app[TOKEN] = token
    app[SESSION] = session_factory
    app.router.add_post("/v1/orders/preview", handle, name="preview")
    app.router.add_post("/v1/orders", handle, name="create")
    app.router.add_get(r"/v1/orders/{id:[0-9]{1,10}}/edit", handle, name="read", allow_head=False)
    app.router.add_patch(r"/v1/orders/{id:[0-9]{1,10}}/edit", handle, name="edit")
    app.router.add_post(r"/v1/orders/{id:[0-9]{1,10}}/payments", handle, name="payment")
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=8090, access_log=None)
