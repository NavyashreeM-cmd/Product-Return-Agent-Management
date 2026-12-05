from datetime import timedelta
from backend.database import SessionLocal, Base, engine, init_db, now
from backend.models import Order, RMA, Ticket, ReturnEvent


def _o(oid, email, name, tier, item, sku, cat, price, days, status=None):
    return Order(
        order_id=oid,
        customer_email=email,
        customer_name=name,
        tier=tier,
        item_name=item,
        sku=sku,
        category=cat,
        condition="delivered",
        price=price,
        purchased_at=now() - timedelta(days=days + 3),
        delivered_at=now() - timedelta(days=days),
        return_status=status,
    )


def seed(force: bool = True):
    init_db()
    with SessionLocal() as db:
        if db.query(Order).count() and not force:
            return
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        db.add_all([
            _o("ORD-101", "alice@example.com", "Alice Johnson", "gold", "Wireless Headphones", "SKU-AUD-101", "electronics", 79.99, 5),
            _o("ORD-102", "bob@example.com", "Bob Smith", "standard", "Wool Jacket", "SKU-APP-102", "apparel", 120.00, 45),
            _o("ORD-103", "carol@example.com", "Carol Diaz", "standard", "Clearance Sneakers", "SKU-FS-103", "final_sale", 59.99, 8),
            _o("ORD-104", "dave@example.com", "Dave Lee", "gold", "UltraBook Pro 14\" Laptop", "SKU-EL-104", "electronics", 1299.00, 4),
            _o("ORD-105", "eve@example.com", "Eve Martin", "standard", "Smart Blender X", "SKU-EL-105", "electronics", 149.50, 60),
            _o("ORD-106", "frank@example.com", "Frank Okafor", "standard", "Gourmet Cheese Box", "SKU-PER-106", "perishable", 45.00, 3),
            _o("ORD-107", "grace@example.com", "Grace Kim", "silver", "Running Shoes", "SKU-APP-107", "apparel", 85.00, 10),
            _o("ORD-108", "heidi@example.com", "Heidi Brandt", "standard", "Silk Scarf", "SKU-APP-108", "apparel", 95.00, 6),
            _o("ORD-109", "ivan@example.com", "Ivan Petrov", "silver", "Artisan Ceramic Vase", "SKU-HOM-109", "home", 64.00, 9, "In Transit"),
            _o("ORD-110", "julia@example.com", "Julia Chen", "platinum", "Studio 4K Monitor 27\"", "SKU-EL-110", "electronics", 420.00, 12),
            # Heidi's earlier returns (3 in the last 30 days -> abuse check)
            _o("ORD-098", "heidi@example.com", "Heidi Brandt", "standard", "Denim Jeans", "SKU-APP-098", "apparel", 70.00, 28, "Label Issued"),
            _o("ORD-099", "heidi@example.com", "Heidi Brandt", "standard", "Cotton Dress", "SKU-APP-099", "apparel", 65.00, 20, "Label Issued"),
            _o("ORD-100", "heidi@example.com", "Heidi Brandt", "standard", "Leather Belt", "SKU-APP-100", "apparel", 40.00, 12, "Label Issued"),
        ])
        for i, (oid, amt, ago) in enumerate([("ORD-098", 70.0, 15), ("ORD-099", 65.0, 9), ("ORD-100", 40.0, 4)]):
            rid = f"RMA-90{i}1"
            db.add(RMA(
                rma_id=rid,
                order_id=oid,
                customer_email="heidi@example.com",
                resolution_type="refund",
                reason="changed_mind",
                is_opened=False,
                amount=amt,
                restocking_fee=0.0,
                status="Label Issued",
                tracking_number=f"1Z999AA10190{i}1",
                carrier="UPS Ground Returns",
                label_url=f"/api/rmas/{rid}/label",
                created_at=now() - timedelta(days=ago),
                updated_at=now() - timedelta(days=ago),
            ))
            db.add(ReturnEvent(
                order_id=oid,
                rma_id=rid,
                actor="agent",
                event_type="rma_created",
                details=f"RMA {rid} issued for refund (${amt:.2f})",
                created_at=now() - timedelta(days=ago),
            ))

        db.add(RMA(
            rma_id="RMA-8820",
            order_id="ORD-109",
            customer_email="ivan@example.com",
            resolution_type="exchange",
            reason="damaged",
            is_opened=True,
            amount=64.00,
            restocking_fee=0.0,
            status="In Transit",
            tracking_number="1Z999AA1018820",
            carrier="UPS Ground Returns",
            label_url="/api/rmas/RMA-8820/label",
            notes="Customer shipped damaged vase back for replacement.",
            created_at=now() - timedelta(days=2),
            updated_at=now() - timedelta(days=1),
        ))
        db.add(ReturnEvent(
            order_id="ORD-109",
            rma_id="RMA-8820",
            actor="agent",
            event_type="rma_created",
            details="RMA-8820 issued for exchange ($64.00)",
            created_at=now() - timedelta(days=2),
        ))
        db.add(ReturnEvent(
            order_id="ORD-109",
            rma_id="RMA-8820",
            actor="ops_admin",
            event_type="rma_status_updated",
            details="Carrier scan: package In Transit via UPS Ground Returns",
            created_at=now() - timedelta(days=1),
        ))
        db.commit()


if __name__ == "__main__":
    seed(True)
    print("Database seeded.")
