import asyncio
import json
import os
from pathlib import Path

from services.parser import parse_order_text


def current_catalog() -> list[dict]:
    raw = json.loads(Path("data/current_products.json").read_text(encoding="utf-8"))
    return [
        {
            "product_id": index,
            "name": item["name"],
            "dosage": item.get("dosage"),
            "price": item.get("price"),
            "aliases": item.get("aliases", []),
        }
        for index, item in enumerate(raw, start=1)
    ]


def parse(text: str) -> dict:
    os.environ["GEMINI_API_KEY"] = ""
    return asyncio.run(parse_order_text(text, catalog_products=current_catalog()))


def test_tom_yum_short_alias() -> None:
    result = parse("tom yum x50")
    item = result["items"][0]
    assert item["product_name"] == "Tom Yum Gummies 300 mg"
    assert item["quantity"] == 50
    assert item["product_id"] == 14


def test_tom_yum_generic_dosage_form() -> None:
    result = parse("gummies 300mg 50pcs")
    item = result["items"][0]
    assert item["product_name"] == "Tom Yum Gummies 300 mg"
    assert item["dosage"] == 300
    assert item["quantity"] == 50
    assert item["product_id"] == 14


def test_tom_yum_legacy_spelling_still_works() -> None:
    result = parse("tom yam 3pcs")
