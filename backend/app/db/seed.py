"""Idempotent database seed script creating 3 test customers and 7 orders."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from loguru import logger
from sqlalchemy import select

from app.db.models import Customer, Order
from app.db.session import async_session_factory, close_db, init_db


async def seed_data() -> None:
    """Populate PostgreSQL with realistic Phase 2 test customers and orders."""
    await init_db()
    now = datetime.now(UTC)

    customers_spec = [
        {
            "full_name": "Alex Rivera",
            "email": "alex.rivera@example.com",
            "phone": "9876543210",
            "orders": [
                {
                    "id": "ORD-1001",
                    "item_name": "Wireless Headphones",
                    "status": "out_for_delivery",
                    "total_amount": Decimal("149.99"),
                    "is_final_sale": False,
                    "delivered_at": None,
                    "estimated_delivery": "Today by 6:00 PM",
                },
                {
                    "id": "ORD-1002",
                    "item_name": "Mechanical Keyboard",
                    "status": "delivered",
                    "total_amount": Decimal("129.00"),
                    "is_final_sale": False,
                    "delivered_at": now - timedelta(days=3),
                    "estimated_delivery": "Delivered 3 days ago",
                },
            ],
        },
        {
            "full_name": "Priya Nair",
            "email": "priya.nair@example.com",
            "phone": "9876543211",
            "orders": [
                {
                    "id": "ORD-1003",
                    "item_name": "Smartwatch",
                    "status": "delivered",
                    "total_amount": Decimal("249.50"),
                    "is_final_sale": False,
                    "delivered_at": now - timedelta(days=25),
                    "estimated_delivery": "Delivered 25 days ago",
                },
                {
                    "id": "ORD-1004",
                    "item_name": "Clearance Earbuds",
                    "status": "delivered",
                    "total_amount": Decimal("39.99"),
                    "is_final_sale": True,
                    "delivered_at": now - timedelta(days=2),
                    "estimated_delivery": "Delivered 2 days ago",
                },
            ],
        },
        {
            "full_name": "Sam Carter",
            "email": "sam.carter@example.com",
            "phone": "9876543212",
            "orders": [
                {
                    "id": "ORD-1005",
                    "item_name": "4K Monitor",
                    "status": "processing",
                    "total_amount": Decimal("399.00"),
                    "is_final_sale": False,
                    "delivered_at": None,
                    "estimated_delivery": "Ships tomorrow",
                },
                {
                    "id": "ORD-1006",
                    "item_name": "USB-C Hub",
                    "status": "shipped",
                    "total_amount": Decimal("49.99"),
                    "is_final_sale": False,
                    "delivered_at": None,
                    "estimated_delivery": "Arriving Thursday",
                },
                {
                    "id": "ORD-1007",
                    "item_name": "Laptop Stand",
                    "status": "cancelled",
                    "total_amount": Decimal("59.00"),
                    "is_final_sale": False,
                    "delivered_at": None,
                    "estimated_delivery": "Cancelled",
                },
            ],
        },
    ]

    async with async_session_factory() as session:
        customers_created = 0
        orders_created = 0

        for c_spec in customers_spec:
            existing_customer = await session.scalar(
                select(Customer).where(Customer.phone == c_spec["phone"])
            )
            if existing_customer is None:
                customer = Customer(
                    full_name=c_spec["full_name"],
                    email=c_spec["email"],
                    phone=c_spec["phone"],
                )
                session.add(customer)
                await session.flush()
                customers_created += 1
            else:
                customer = existing_customer

            for o_spec in c_spec["orders"]:
                existing_order = await session.get(Order, o_spec["id"])
                if existing_order is None:
                    session.add(
                        Order(
                            id=o_spec["id"],
                            customer_id=customer.id,
                            item_name=o_spec["item_name"],
                            status=o_spec["status"],
                            total_amount=o_spec["total_amount"],
                            is_final_sale=o_spec["is_final_sale"],
                            delivered_at=o_spec["delivered_at"],
                            estimated_delivery=o_spec["estimated_delivery"],
                        )
                    )
                    orders_created += 1

        await session.commit()
        logger.info(
            f"Seed complete: {customers_created} new customer(s), {orders_created} new order(s)."
        )


async def _main() -> None:
    try:
        await seed_data()
    finally:
        await close_db()


if __name__ == "__main__":
    asyncio.run(_main())
