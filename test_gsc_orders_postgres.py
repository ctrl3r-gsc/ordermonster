import asyncio
import os
import unittest
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import assembly_api
from db.models import Base, Order, OrderItem, Product, Shop
from db.session import SessionLocal, engine
from gsc_orders_api import create_app
from services.orders import add_payment_to_order, create_order_from_parsed


@unittest.skipUnless(os.getenv("GSC_ORDERS_TEST_POSTGRES") == "1", "requires a disposable PostgreSQL database")
class OrderEditorTest(unittest.IsolatedAsyncioTestCase):
    async def test_shared_orders(self):
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text(Path("migration/gsc_orders.sql").read_text(encoding="utf-8")))
            await conn.execute(text("CREATE ROLE gscworld_order_writer LOGIN PASSWORD 'integration-writer'"))
            for statement in Path("migration/gsc_order_permissions.sql").read_text(encoding="utf-8").split(";"):
                if statement.strip():
                    await conn.execute(text(statement))
        self.addAsyncCleanup(engine.dispose)
        scoped_engine = create_async_engine(engine.url.set(username="gscworld_order_writer", password="integration-writer"))
        self.addAsyncCleanup(scoped_engine.dispose)
        scoped_session = async_sessionmaker(scoped_engine, expire_on_commit=False)
        async with SessionLocal.begin() as session:
            shop = Shop(name="TEST SHOP", price_modifier=Decimal("5"))
            p1 = Product(name="Test Product", sku="test-product", price=Decimal("100"), is_active=True)
            p2 = Product(name="Sample Item", sku="sample-item", price=Decimal("50"), is_active=True)
            session.add_all((shop, p1, p2))
            await session.flush()
            shop_id, p1_id, p2_id = shop.id, p1.id, p2.id
        key = "k" * 32
        auth = {"Authorization": "Bearer " + key, "X-GSC-Actor": "operator"}
        async with TestClient(TestServer(create_app(key, scoped_session))) as client:
            preview = await client.post("/v1/orders/preview", headers=auth, json={
                "text": "TEST SHOP\ntest-product x 2\n1 x sample-item gift\nUnparsed note",
            })
            self.assertEqual(preview.status, 200)
            preview_data = await preview.json()
            self.assertEqual(preview_data["shopId"], str(shop_id))
            self.assertEqual([(line["productId"], line["quantity"], line["gift"]) for line in preview_data["lines"]],
                             [(str(p1_id), 2, False), (str(p2_id), 1, True)])
            self.assertIn("Unparsed note", preview_data["unmatched"])

            command = {"requestId": str(uuid4()), "shopId": shop_id, "lines": [
                {"productId": p1_id, "quantity": 2}, {"productId": p2_id, "quantity": 1, "gift": True},
            ]}
            self.assertEqual((await client.post("/v1/orders", json=command)).status, 401)

            async def telegram_create():
                async with SessionLocal() as session:
                    existing_shop = await session.get(Shop, shop_id)
                    return await create_order_from_parsed(session, {"items": [
                        {"product_id": p1_id, "quantity": 1},
                    ]}, existing_shop, 999)

            first, retried, telegram = await asyncio.gather(client.post("/v1/orders", headers=auth, json=command),
                client.post("/v1/orders", headers=auth, json=command), telegram_create())
            self.assertEqual(first.status, 201)
            self.assertEqual(retried.status, 201)
            saved = await first.json()
            self.assertEqual(await retried.json(), saved)
            self.assertNotEqual(int(saved["number"]), telegram.display_number)
            self.assertEqual(saved["total"], "210.00")
            self.assertEqual([line["unitPrice"] for line in saved["lines"]], ["105.00", "0.00"])
            order_id = int(saved["id"])
            async with SessionLocal.begin() as session:
                await add_payment_to_order(session, order_id, "cash", Decimal("100"))

            path = f"/v1/orders/{order_id}/edit"
            before = await (await client.get(path, headers=auth)).json()
            edit = {"requestId": str(uuid4()), "revision": before["revision"], "lines": [
                {"id": int(before["lines"][0]["id"]), "productId": p1_id, "quantity": 3, "unitPrice": "30.50"},
                {"productId": p2_id, "quantity": 1, "gift": True},
            ]}
            result = await client.patch(path, headers=auth, json=edit)
            self.assertEqual(result.status, 200)
            amended = await result.json()
            self.assertEqual(amended["total"], "91.50")
            self.assertEqual(amended["payment"], "paid")
            self.assertEqual(amended["paid"], "100.00")
            self.assertEqual(amended["lines"][0]["id"], before["lines"][0]["id"])
            self.assertNotEqual(amended["lines"][1]["id"], before["lines"][1]["id"])
            self.assertEqual((await client.patch(path, headers=auth, json=edit)).status, 200)
            self.assertEqual((await client.patch(path, headers=auth, json={**edit, "requestId": str(uuid4())})).status, 409)
            self.assertEqual((await client.patch(path, headers=auth, json={**edit, "lines": []})).status, 422)
            async with TestClient(TestServer(assembly_api.create_app(key))) as assembly:
                exported = await assembly.get("/v1/orders", headers={"Authorization": "Bearer " + key})
                self.assertEqual(exported.status, 200)
                entry = next(row for row in (await exported.json())["orders"] if row["id"] == saved["id"])
                self.assertEqual({(row["product_id"], row["quantity"]) for row in entry["items"]},
                                 {(str(p1_id), "3"), (str(p2_id), "1")})
            async with SessionLocal() as session:
                self.assertEqual(len((await session.scalars(select(Order))).all()), 2)
                self.assertEqual((await session.get(Product, p1_id)).price, Decimal("100"))
                self.assertEqual(len((await session.scalars(select(OrderItem).where(OrderItem.order_id == order_id))).all()), 2)
