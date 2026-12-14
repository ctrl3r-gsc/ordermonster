"""Order commands shared with GSC World. The Telegram app and Assembly read the same orders."""

import hashlib
import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select, text

from db.models import DeliveryStatus, Order, OrderItem, Product, Shop
from services.catalog import active_catalog, catalog_for_parser
from services.gsc_order_text import GREETING, parse_short_line
from services.orders import (add_payment, allocate_order_display_number, all_shops, calculated_unit_price, display_order_number,
                             get_order, lock_order_for_write, match_existing_shop_name, order_with_relations,
                             paid_amount, recalculate_order_total, remaining_amount)
from services.parser import fallback_parse_order_text, resolve_products_for_order

Identifier = Annotated[int, Field(strict=True, gt=0, le=2147483647)]
Money = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]
MAX_TOTAL = Decimal("9999999999.99")


class CommandModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LineDraft(CommandModel):
    id: Identifier | None = None
    productId: Identifier
    quantity: Identifier
    gift: bool = False
    unitPrice: Money | None = None


class OrderCommand(CommandModel):
    requestId: UUID
    lines: list[LineDraft] = Field(min_length=1, max_length=200)


class CreateOrder(OrderCommand):
    shopId: Identifier


class EditOrder(OrderCommand):
    revision: str = Field(pattern="^[0-9a-f]{64}$")


class Preview(CommandModel):
    text: str = Field(min_length=1, max_length=8000)


class RecordPayment(CommandModel):
    requestId: UUID
    method: Literal["cash", "transaction", "crypto"]
    amount: Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2)] | None = None
    expectedRemaining: Money


class OrderProblem(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def editor_order(order):
    lines = [
        {"id": str(item.id), "productId": str(item.product_id), "name": item.product.name,
         "quantity": item.quantity, "gift": item.is_gift,
         "unitPrice": str(Decimal("0.00") if item.is_gift else item.price_per_unit)}
        for item in sorted(order.items, key=lambda item: item.id)
    ]
    revision = fingerprint([order.shop_id, order.delivery_status.value,
                            [{key: value for key, value in line.items() if key != "name"} for line in lines]])
    return {"id": str(order.id), "number": str(display_order_number(order)), "shopId": str(order.shop_id),
            "shopName": order.shop.name, "revision": revision, "lines": lines,
            "createdAt": order.created_at.isoformat(), "total": str(order.total_amount or Decimal("0.00")),
            "updatedAt": order.updated_at.isoformat(),
            "payment": order.payment_status.value, "paid": str(paid_amount(order)),
            "payments": [{"id": str(payment.id), "method": payment.payment_method.value, "amount": str(payment.amount),
                          "at": payment.created_at.isoformat() if payment.created_at else None}
                         for payment in sorted(order.payments, key=lambda value: value.id)],
            "editable": order.delivery_status == DeliveryStatus.pending_shipment}


async def get_editor_order(session, order_id):
    order = await session.scalar(order_with_relations(order_id))
    if order is None:
        raise OrderProblem(404, "Order not found.")
    return editor_order(order)


async def resolve_lines(session, shop, drafts, existing):
    seen = set()
    active_ids = {line.productId for line in drafts if line.id is None}
    prices = {product.id: product for product in await session.scalars(
        select(Product).where(Product.id.in_(active_ids), Product.is_active.is_(True))
    )} if active_ids else {}
    prepared = []
    total = Decimal("0.00")
    for line in drafts:
        target = None
        if line.id is not None:
            if line.id in seen:
                raise OrderProblem(422, "An existing line was submitted twice.")
            seen.add(line.id)
            target = existing.get(line.id)
            if target is None or target.product_id != line.productId:
                raise OrderProblem(409, "An order line changed. Reload the order and review it.")
        product = target.product if target else prices.get(line.productId)
        if product is None:
            raise OrderProblem(409, "A product is no longer available. Review the draft.")
        if line.gift:
            price = Decimal("0.00")
        elif line.unitPrice is not None:
            price = line.unitPrice
        else:
            price = calculated_unit_price(product, shop)
        total += price * line.quantity
        prepared.append((target, {"product_id": line.productId, "quantity": line.quantity,
                                  "price_per_unit": price, "is_gift": line.gift}))
    if total > MAX_TOTAL:
        raise OrderProblem(422, "The order total is outside the supported range.")
    return prepared, total


async def apply_order_command(session, actor, command, order_id=None):
    request_id = str(command.requestId)
    digest = fingerprint([order_id, command.model_dump(mode="json")])
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(actor), func.hashtext(request_id))))
    receipt = (await session.execute(text(
        "SELECT fingerprint, result FROM public.gsc_order_command WHERE actor = :actor AND request_id = CAST(:key AS uuid)"
    ), {"actor": actor, "key": request_id})).mappings().first()
    if receipt:
        if receipt["fingerprint"] != digest:
            raise OrderProblem(409, "This save request was used for another draft.")
        return receipt["result"]

    if isinstance(command, RecordPayment):
        try:
            order = await lock_order_for_write(session, order_id)
        except ValueError:
            raise OrderProblem(404, "Order not found.") from None
        remaining = remaining_amount(order)
        if command.expectedRemaining != remaining:
            raise OrderProblem(409, "The balance changed. Reload the order before recording a payment.")
        amount = remaining if command.amount is None else command.amount
        if not remaining or amount > remaining:
            raise OrderProblem(422, "Enter a payment up to the remaining balance.")
        order = await add_payment(session, order, command.method, amount)
        order.updated_at = datetime.now(timezone.utc)
        await session.flush()
    elif order_id is None:
        if any(line.id is not None for line in command.lines):
            raise OrderProblem(422, "A new order cannot contain existing line IDs.")
        shop = await session.get(Shop, command.shopId)
        if shop is None:
            raise OrderProblem(404, "Shop not found.")
        prepared, total = await resolve_lines(session, shop, command.lines, {})
        order = Order(display_number=await allocate_order_display_number(session), shop_id=shop.id, user_id=0,
                      total_amount=total)
        session.add(order)
        await session.flush()
        for _, values in prepared:
            session.add(OrderItem(order_id=order.id, **values))
        await session.flush()
        order = await get_order(session, order.id)
    else:
        try:
            order = await lock_order_for_write(session, order_id)
        except ValueError:
            raise OrderProblem(404, "Order not found.") from None
        edit = editor_order(order)
        if not edit["editable"]:
            raise OrderProblem(409, "A shipped or delivered order cannot be edited here.")
        if command.revision != edit["revision"]:
            raise OrderProblem(409, "The order changed while you were editing. Reload it and review the draft.")
        existing = {line.id: line for line in order.items}
        prepared, _ = await resolve_lines(session, order.shop, command.lines, existing)
        retained = {target.id for target, _ in prepared if target is not None}
        for target, values in prepared:
            if target is None:
                session.add(OrderItem(order_id=order.id, **values))
            else:
                for field, value in values.items():
                    setattr(target, field, value)
        for key in existing.keys() - retained:
            await session.delete(existing[key])
        order.updated_at = datetime.now(timezone.utc)
        await session.flush()
        session.expire(order, ["items"])
        order = await recalculate_order_total(session, await get_order(session, order.id))

    saved = editor_order(order)
    await session.execute(text(
        """INSERT INTO public.gsc_order_command (actor, request_id, fingerprint, result)
           VALUES (:actor, CAST(:key AS uuid), :fingerprint, CAST(:result AS jsonb))"""
    ), {"actor": actor, "key": request_id, "fingerprint": digest, "result": json.dumps(saved)})
    return saved


async def preview_order(session, raw):
    shops = await all_shops(session)
    products = await active_catalog(session)
    catalog = catalog_for_parser(products)
    draft = resolve_products_for_order(fallback_parse_order_text(raw, [shop.name for shop in shops]), catalog, raw)
    source = [line.strip() for line in raw.splitlines() if line.strip()]
    explicit_names = {re.sub(r"^(?:shop|store)\s*:\s*", "", line, flags=re.IGNORECASE).casefold() for line in source}
    explicit_shops = [candidate for candidate in shops if candidate.name.casefold() in explicit_names]
    shop = (explicit_shops[0] if len(explicit_shops) == 1 else
            match_existing_shop_name(draft.shop_name, shops) if not explicit_shops and not draft.needs_shop_clarification else None)
    names = {}
    for product in products:
        for name in (product.name, product.sku):
            names.setdefault(" ".join(name.lower().split()), set()).add(product.id)
    parsed = {}
    for item in draft.items:
        # The dense single-line parser can return items without a line index.
        # Attach them to their source line so a stronger match replaces them.
        index = 0 if len(source) == 1 else item.line_index
        parsed.setdefault(index, []).append({
            "productId": str(item.product_id) if item.product_id else None, "quantity": item.quantity,
            "gift": item.is_gift, "label": item.original_text or item.raw_product_text or item.product_name,
        })
    lines = []
    unmatched = []
    family = None
    products_by_sku = {product.sku: product for product in products}
    for index, line in enumerate(source):
        if GREETING.fullmatch(line) or (shop and line.casefold() == shop.name.casefold()):
            parsed.pop(index, None)
            continue
        shortcut = parse_short_line(line, family, products_by_sku)
        gift_marker = re.search(r"\s+(?:gift|free|подарок)\s*$", line, re.IGNORECASE)
        clean = line[:gift_marker.start()].strip() if gift_marker else line
        parts = re.split(r"\s+[xх×]\s+", clean, maxsplit=1, flags=re.IGNORECASE)
        exact = None
        if len(parts) == 2:
            label, amount = (parts[1], parts[0]) if parts[0].isdigit() else parts
            matches = names.get(" ".join(label.lower().split()), set())
            if re.fullmatch(r"\d{1,10}", amount) and 0 < int(amount) < 2**31 and len(matches) == 1:
                exact = {"productId": str(next(iter(matches))), "quantity": int(amount), "gift": bool(gift_marker), "label": line}
        if exact or shortcut:
            row, family = shortcut if shortcut else (exact, None)
            lines.append(exact or row)
            parsed.pop(index, None)
            continue
        elif re.match(r"^(shop|store|address|phone|contact|total|итого)\s*:", line, re.IGNORECASE):
            parsed.pop(index, None)
            continue
        elif index in parsed:
            lines.extend(parsed[index])
        else:
            unmatched.append(line)
        parsed.pop(index, None)
        family = None
    lines.extend(line for items in parsed.values() for line in items)
    return {"shopId": str(shop.id) if shop else None, "lines": lines, "unmatched": unmatched}
