"""Forward newly recorded OrderMonster payments to the configured Telegram chat."""
import asyncio
import logging
from decimal import Decimal
from html import escape

from aiogram import Bot
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from db.models import BotSetting, Order, OrderPayment
from db.session import SessionLocal
from services.notifications import get_notification_chat_id, new_order_notification_keyboard
from services.orders import display_order_number

logger = logging.getLogger(__name__)
CURSOR_KEY = "payment_notifications_last_id"


def _money(value: Decimal | int | str | None) -> str:
    amount = Decimal(str(value or 0))
    return f"{amount:,.2f}".rstrip("0").rstrip(".")


def _label(value) -> str:
    return str(getattr(value, "value", value) or "unknown").replace("_", " ").title()


def _message(payment: OrderPayment) -> str:
    order = payment.order
    return "\n".join([
        f"💳 <b>Payment received for order #{display_order_number(order)}</b>",
        "",
        f"🏪 Shop: <b>{escape(order.shop.name)}</b>",
        f"💰 Amount: <b>{_money(payment.amount)} THB</b>",
        f"💵 Method: {_label(payment.payment_method)}",
        f"📊 Status: {_label(order.payment_status)}",
        f"✅ Paid: {_money(sum((item.amount for item in order.payments), Decimal('0')))} THB",
        f"⏳ Remaining: {_money((order.total_amount or 0) - sum((item.amount for item in order.payments), Decimal('0')))} THB",
    ])


async def publish_new_payments(bot: Bot) -> int:
    async with SessionLocal() as session:
        chat_id = await get_notification_chat_id(session)
        if chat_id is None:
            return 0
        setting = await session.get(BotSetting, CURSOR_KEY)
        latest = await session.scalar(select(func.max(OrderPayment.id)))
        if setting is None:
            session.add(BotSetting(key=CURSOR_KEY, value=str(latest or 0)))
            await session.commit()
            return 0
        try:
            cursor = int(setting.value)
        except (TypeError, ValueError):
            cursor = 0
        payments = list(await session.scalars(
            select(OrderPayment).where(OrderPayment.id > cursor)
            .options(selectinload(OrderPayment.order).selectinload(Order.shop),
                     selectinload(OrderPayment.order).selectinload(Order.payments))
            .order_by(OrderPayment.id).limit(100)
        ))
        if not payments:
            return 0
        sent = 0
        for payment in payments:
            await bot.send_message(chat_id, _message(payment), reply_markup=new_order_notification_keyboard(), parse_mode="HTML")
            setting.value = str(payment.id)
            sent += 1
        await session.commit()
        return sent


async def payment_loop(bot: Bot) -> None:
    while True:
        try:
            await publish_new_payments(bot)
        except Exception as error:
            logger.warning("Payment notification loop failed (%s)", type(error).__name__)
        await asyncio.sleep(15)
