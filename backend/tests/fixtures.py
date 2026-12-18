"""Deterministic Phase 3 database fixtures using fixed UTC timestamps."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Customer, HandoffTicket, Order, Refund, ReturnRequest
from app.rules.policy_config import RefundStatus, ReturnStatus

FIXED_NOW = datetime(2026, 12, 17, 12, 0, 0, tzinfo=UTC)

FIXTURE_CUSTOMER_PHONE_A = "9000000001"
FIXTURE_CUSTOMER_PHONE_B = "9000000002"

FIXTURE_ORDER_IDS = (
    "ORD-2001",  # Eligible processing prepaid (cancelable)
    "ORD-2002",  # Eligible delivered within 14d (returnable)
    "ORD-2003",  # Existing active PROCESSING refund
    "ORD-2004",  # Existing COMPLETED refund
    "ORD-2005",  # Existing FAILED refund
    "ORD-2006",  # Existing PICKUP_SCHEDULED return
    "ORD-2007",  # High-value > INR 5,000 (INR 6499.00)
    "ORD-2008",  # Damaged item delivered 24h ago
    "ORD-2009",  # Expired return window (delivered 15d ago)
    "ORD-2010",  # Unpaid order (payment_status='pending')
    "ORD-2011",  # Customer B owned order (cross-customer isolation test)
)


async def cleanup_phase3_fixtures(db: AsyncSession) -> None:
    """Remove only isolated Phase 3 fixture records, keeping ORD-1001..ORD-1007 untouched."""
    await db.execute(delete(HandoffTicket).where(HandoffTicket.order_id.in_(FIXTURE_ORDER_IDS)))
    await db.execute(delete(Refund).where(Refund.order_id.in_(FIXTURE_ORDER_IDS)))
    await db.execute(delete(ReturnRequest).where(ReturnRequest.order_id.in_(FIXTURE_ORDER_IDS)))
    await db.execute(delete(Order).where(Order.id.in_(FIXTURE_ORDER_IDS)))
    await db.execute(
        delete(Customer).where(
            Customer.phone.in_((FIXTURE_CUSTOMER_PHONE_A, FIXTURE_CUSTOMER_PHONE_B))
        )
    )
    await db.commit()


async def seed_phase3_fixtures(db: AsyncSession) -> dict[str, str]:
    """Create deterministic fixed-clock test customers, orders, refunds, and returns."""
    await cleanup_phase3_fixtures(db)

    cust_a = Customer(
        full_name="Test Buyer A",
        email="phase3.buyer.a@example.com",
        phone=FIXTURE_CUSTOMER_PHONE_A,
    )
    cust_b = Customer(
        full_name="Test Buyer B",
        email="phase3.buyer.b@example.com",
        phone=FIXTURE_CUSTOMER_PHONE_B,
    )
    db.add_all([cust_a, cust_b])
    await db.flush()

    orders = [
        Order(
            id="ORD-2001",
            customer_id=cust_a.id,
            item_name="Wireless Mouse",
            status="processing",
            total_amount=Decimal("1499.00"),
            currency="INR",
            payment_status="paid",
            payment_method="upi",
            is_final_sale=False,
            delivered_at=None,
            estimated_delivery="Ships tomorrow",
        ),
        Order(
            id="ORD-2002",
            customer_id=cust_a.id,
            item_name="Desk Lamp",
            status="delivered",
            total_amount=Decimal("1999.00"),
            currency="INR",
            payment_status="paid",
            payment_method="card",
            is_final_sale=False,
            delivered_at=FIXED_NOW - timedelta(days=5),
            estimated_delivery="Delivered 5 days ago",
        ),
        Order(
            id="ORD-2003",
            customer_id=cust_a.id,
            item_name="Laptop Sleeve",
            status="cancelled",
            total_amount=Decimal("899.00"),
            currency="INR",
            payment_status="paid",
            payment_method="upi",
            is_final_sale=False,
            delivered_at=None,
            estimated_delivery="Cancelled",
        ),
        Order(
            id="ORD-2004",
            customer_id=cust_a.id,
            item_name="USB Cable",
            status="refunded",
            total_amount=Decimal("499.00"),
            currency="INR",
            payment_status="refunded",
            payment_method="upi",
            is_final_sale=False,
            delivered_at=FIXED_NOW - timedelta(days=6),
            estimated_delivery="Delivered",
        ),
        Order(
            id="ORD-2005",
            customer_id=cust_a.id,
            item_name="Webcam Pro",
            status="cancelled",
            total_amount=Decimal("2499.00"),
            currency="INR",
            payment_status="paid",
            payment_method="card",
            is_final_sale=False,
            delivered_at=None,
            estimated_delivery="Cancelled",
        ),
        Order(
            id="ORD-2006",
            customer_id=cust_a.id,
            item_name="Bluetooth Speaker",
            status="delivered",
            total_amount=Decimal("2999.00"),
            currency="INR",
            payment_status="paid",
            payment_method="upi",
            is_final_sale=False,
            delivered_at=FIXED_NOW - timedelta(days=4),
            estimated_delivery="Delivered 4 days ago",
        ),
        Order(
            id="ORD-2007",
            customer_id=cust_a.id,
            item_name="Studio Headphones",
            status="delivered",
            total_amount=Decimal("6499.00"),
            currency="INR",
            payment_status="paid",
            payment_method="card",
            is_final_sale=False,
            delivered_at=FIXED_NOW - timedelta(days=3),
            estimated_delivery="Delivered 3 days ago",
        ),
        Order(
            id="ORD-2008",
            customer_id=cust_a.id,
            item_name="Ceramic Mug",
            status="delivered",
            total_amount=Decimal("599.00"),
            currency="INR",
            payment_status="paid",
            payment_method="upi",
            is_final_sale=False,
            delivered_at=FIXED_NOW - timedelta(hours=24),
            estimated_delivery="Delivered yesterday",
        ),
        Order(
            id="ORD-2009",
            customer_id=cust_a.id,
            item_name="Standing Mat",
            status="delivered",
            total_amount=Decimal("1799.00"),
            currency="INR",
            payment_status="paid",
            payment_method="upi",
            is_final_sale=False,
            delivered_at=FIXED_NOW - timedelta(days=15),
            estimated_delivery="Delivered 15 days ago",
        ),
        Order(
            id="ORD-2010",
            customer_id=cust_a.id,
            item_name="Gaming Mousepad",
            status="cancelled",
            total_amount=Decimal("799.00"),
            currency="INR",
            payment_status="pending",
            payment_method="upi",
            is_final_sale=False,
            delivered_at=None,
            estimated_delivery="Cancelled",
        ),
        Order(
            id="ORD-2011",
            customer_id=cust_b.id,
            item_name="Portable SSD",
            status="processing",
            total_amount=Decimal("3999.00"),
            currency="INR",
            payment_status="paid",
            payment_method="card",
            is_final_sale=False,
            delivered_at=None,
            estimated_delivery="Ships tomorrow",
        ),
    ]
    db.add_all(orders)
    await db.flush()

    db.add_all(
        [
            Refund(
                refund_reference="REF-FIX-PROC",
                customer_id=cust_a.id,
                order_id="ORD-2003",
                return_id=None,
                amount=Decimal("899.00"),
                currency="INR",
                reason="Cancelled order",
                status=RefundStatus.PROCESSING.value,
                payment_reference="PAY-FIX-1",
                idempotency_key="idem:fix:proc",
                policy_version="1.0",
                requested_at=FIXED_NOW - timedelta(days=1),
                expected_completion_at=FIXED_NOW + timedelta(days=6),
            ),
            Refund(
                refund_reference="REF-FIX-COMP",
                customer_id=cust_a.id,
                order_id="ORD-2004",
                return_id=None,
                amount=Decimal("499.00"),
                currency="INR",
                reason="Returned item",
                status=RefundStatus.COMPLETED.value,
                payment_reference="PAY-FIX-2",
                idempotency_key="idem:fix:comp",
                policy_version="1.0",
                requested_at=FIXED_NOW - timedelta(days=5),
                processed_at=FIXED_NOW - timedelta(days=2),
            ),
            Refund(
                refund_reference="REF-FIX-FAIL",
                customer_id=cust_a.id,
                order_id="ORD-2005",
                return_id=None,
                amount=Decimal("2499.00"),
                currency="INR",
                reason="Gateway failure fixture",
                status=RefundStatus.FAILED.value,
                payment_reference=None,
                idempotency_key="idem:fix:fail",
                policy_version="1.0",
                requested_at=FIXED_NOW - timedelta(days=1),
                failure_reason="Simulated bank reversal timeout",
            ),
            ReturnRequest(
                return_reference="RET-FIX-SCHED",
                customer_id=cust_a.id,
                order_id="ORD-2006",
                reason="no_longer_needed",
                status=ReturnStatus.PICKUP_SCHEDULED.value,
                pickup_reference="PKP-FIX-1",
                pickup_scheduled_at=FIXED_NOW + timedelta(days=2),
                inspection_status="pending",
                idempotency_key="idem:fix:retsched",
                policy_version="1.0",
            ),
        ]
    )
    await db.commit()

    # Verify ORD-1001..ORD-1007 remain intact
    base_count = len((await db.scalars(select(Order).where(Order.id.like("ORD-100%")))).all())
    assert base_count == 7, f"Expected 7 baseline orders ORD-1001..ORD-1007, got {base_count}"

    return {"customer_a": str(cust_a.id), "customer_b": str(cust_b.id)}
