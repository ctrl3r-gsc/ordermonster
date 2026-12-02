"""Batch stock receipts from Telegram via the Assembly internal API."""

import asyncio
import json
import re
from decimal import Decimal, InvalidOperation
from html import escape
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from config import get_settings


router = Router()
ORDER_CHAT_TYPES = (ChatType.PRIVATE, ChatType.GROUP, ChatType.SUPERGROUP)


class BuyFlow(StatesGroup):
    lines = State()
    edit = State()


UNIT_ALIASES = {
    "g": "g", "gram": "g", "grams": "g",
    "kg": "kg", "kilo": "kg", "kilos": "kg", "kilogram": "kg", "kilograms": "kg",
    "ml": "ml", "milliliter": "ml", "milliliters": "ml",
    "l": "l", "liter": "l", "liters": "l", "litre": "l", "litres": "l",
    "pc": "pcs", "pcs": "pcs", "piece": "pcs", "pieces": "pcs", "шт": "pcs",
    "pack": "pack", "packs": "pack", "package": "pack", "packages": "pack",
    "roll": "roll", "rolls": "roll",
}
UNIT_DIMENSIONS = {
    "g": ("mass", Decimal("1")), "kg": ("mass", Decimal("1000")),
    "ml": ("volume", Decimal("1")), "l": ("volume", Decimal("1000")),
    "pcs": ("count", Decimal("1")), "pack": ("pack", Decimal("1")), "roll": ("roll", Decimal("1")),
}
LINE_RE = re.compile(r"^\s*[-*•]?\s*(?P<name>.+?)\s+(?P<quantity>\d+(?:[.,]\d+)?)\s*(?P<unit>[A-Za-zА-Яа-я]+)?\s*$")


def _unit(value: str | None) -> str | None:
    if value is None:
        return None
    return UNIT_ALIASES.get(value.strip().casefold())


def _format_quantity(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.000001")), "f").rstrip("0").rstrip(".") or "0"


def _key(value: str) -> str:
    return " ".join(value.casefold().split())


def _convert_quantity(quantity: Decimal, entered_unit: str | None, stock_unit: str) -> tuple[Decimal, str | None]:
    target = _unit(stock_unit) or stock_unit.casefold()
    source = entered_unit or target
    if source not in UNIT_DIMENSIONS or target not in UNIT_DIMENSIONS:
        return quantity, f"unknown unit (use {stock_unit})"
    source_dimension, source_factor = UNIT_DIMENSIONS[source]
    target_dimension, target_factor = UNIT_DIMENSIONS[target]
    if source_dimension != target_dimension:
        return quantity, f"unit mismatch: item is measured in {stock_unit}"
    return quantity * source_factor / target_factor, None


def parse_receipt_lines(raw_text: str, directory: list[dict]) -> tuple[list[dict], list[str]]:
    """Parse canonical English stock names and convert quantities to stock units."""
    by_name = {_key(item["name"]): item for item in directory}
    parsed: list[dict] = []
    errors: list[str] = []
    for line_number, raw_line in enumerate(re.split(r"[\n;]+", raw_text), start=1):
        line = raw_line.strip()
        if not line:
            continue
        match = LINE_RE.match(line)
        if not match:
            errors.append(f"Line {line_number}: use NAME QUANTITY UNIT, e.g. Flour 4 kg")
            continue
        name = " ".join(match.group("name").split())
        item = by_name.get(_key(name))
        if item is None:
            suggestions = [candidate["name"] for candidate in directory if _key(name) in _key(candidate["name"]) or _key(candidate["name"]) in _key(name)]
            hint = f" (maybe: {', '.join(suggestions[:3])})" if suggestions else ""
            errors.append(f"Line {line_number}: unknown stock item “{name}”{hint}")
            continue
        try:
            quantity = Decimal(match.group("quantity").replace(",", "."))
        except InvalidOperation:
            errors.append(f"Line {line_number}: invalid quantity")
            continue
        entered_unit = _unit(match.group("unit"))
        converted, unit_error = _convert_quantity(quantity, entered_unit, item["unit"])
        if unit_error:
            errors.append(f"Line {line_number}: {name} — {unit_error}")
            continue
        parsed.append({"id": item["id"], "name": item["name"], "type": item["type"], "unit": item["unit"], "quantity": _format_quantity(converted)})
    return parsed, errors


def _buy_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Confirm", callback_data="buy:confirm"),
        InlineKeyboardButton(text="✏️ Edit", callback_data="buy:edit"),
        InlineKeyboardButton(text="✖ Cancel", callback_data="buy:cancel"),
    ]])


def _preview_text(items: list[dict]) -> str:
    lines = ["<b>Stock receipt preview</b>", "", "Check the items before adding:"]
    lines.extend(f"• {escape(item['name'])} — +{escape(item['quantity'])} {escape(item['unit'])}" for item in items)
    lines.append("\nPress Confirm to update Assembly Stock.")
    return "\n".join(lines)


def _fetch_directory() -> list[dict]:
    settings = get_settings()
    if not settings.assembly_api_url or not settings.assembly_api_token:
        raise RuntimeError("Assembly integration is not configured")
    request = Request(
        settings.assembly_api_url.rstrip("/") + "/internal/stock-directory",
        headers={"Authorization": "Bearer " + settings.assembly_api_token},
    )
    with urlopen(request, timeout=20) as response:
        return json.loads(response.read(512 * 1024)).get("items", [])


def _post_receipt(payload: dict) -> dict:
    settings = get_settings()
    request = Request(
        settings.assembly_api_url.rstrip("/") + "/internal/stock-receipts",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": "Bearer " + settings.assembly_api_token, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=20) as response:
            return json.loads(response.read(512 * 1024))
    except HTTPError as error:
        try:
            detail = json.loads(error.read(64 * 1024)).get("detail", "Assembly rejected the receipt")
        except Exception:
            detail = "Assembly rejected the receipt"
        raise RuntimeError(str(detail)) from error
    except URLError as error:
        raise RuntimeError("Assembly is unavailable") from error


async def _prepare(message: Message, raw_text: str, state: FSMContext) -> None:
    try:
        directory = await asyncio.to_thread(_fetch_directory)
        items, errors = parse_receipt_lines(raw_text, directory)
    except Exception:
        await message.reply("Could not load the Assembly Stock directory. Nothing was added.")
        return
    if errors or not items:
        lines = ["<b>Stock receipt was not added.</b>"]
        lines.extend(f"• {escape(error)}" for error in errors or ["No valid lines found."])
        lines.append("\nUse one English stock item per line: <code>Flour 4 kg</code>")
        await message.reply("\n".join(lines), parse_mode="HTML")
        return
    await state.update_data(items=items)
    await state.set_state(BuyFlow.edit)
    await message.reply(_preview_text(items), reply_markup=_buy_keyboard(), parse_mode="HTML")


@router.message(Command("buy"), F.chat.type.in_(ORDER_CHAT_TYPES))
async def buy_command(message: Message, command: CommandObject, state: FSMContext) -> None:
    await state.clear()
    raw_text = (command.args or "").strip()
    if not raw_text:
        await state.set_state(BuyFlow.lines)
        await message.reply("Send the receipt as one English item per line, for example:\n<code>Flour 4 kg\nBrown Sugar 5 kg\nEggs 150 pcs</code>", parse_mode="HTML")
        return
    await _prepare(message, raw_text, state)


@router.message(BuyFlow.lines, F.chat.type.in_(ORDER_CHAT_TYPES))
@router.message(BuyFlow.edit, F.chat.type.in_(ORDER_CHAT_TYPES))
async def buy_lines(message: Message, state: FSMContext) -> None:
    await _prepare(message, message.text or "", state)


@router.callback_query(F.data == "buy:cancel")
async def buy_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    if callback.message:
        await callback.message.edit_text("Stock receipt cancelled.")
    await callback.answer()


@router.callback_query(F.data == "buy:edit")
async def buy_edit(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(BuyFlow.edit)
    if callback.message:
        await callback.message.answer("Send the corrected receipt list. Nothing has been added yet.")
    await callback.answer()


@router.callback_query(F.data == "buy:confirm")
async def buy_confirm(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    items = data.get("items") or []
    if not items:
        await callback.answer("Receipt expired. Send /buy again.", show_alert=True)
        return
    user = callback.from_user
    payload = {
        "actor_telegram_user_id": user.id,
        "actor_display_name": user.full_name or user.username or str(user.id),
        "reason": "Telegram /buy receipt",
        "items": [{"item_id": item["id"], "quantity": item["quantity"]} for item in items],
    }
    try:
        result = await asyncio.to_thread(_post_receipt, payload)
    except Exception as error:
        await callback.answer("Receipt failed", show_alert=True)
        if callback.message:
            await callback.message.answer(f"❌ Stock was not changed: {escape(str(error))}", parse_mode="HTML")
        return
    await state.clear()
    lines = ["<b>✅ Stock updated</b>", ""]
    lines.extend(f"• {escape(item['name'])} — +{escape(item['received'])} {escape(item['unit'])}" for item in result.get("items", []))
    if callback.message:
        await callback.message.edit_text("\n".join(lines), parse_mode="HTML")
    await callback.answer("Stock updated")
