"""Agent tools and deterministic policy engine. All business rules are enforced in code."""
import contextvars
import json
import random
from datetime import timedelta
from pydantic import ValidationError
from sqlalchemy import func, or_
from backend.database import SessionLocal, now
from backend.models import (
    CancelReturnArgs,
    CheckStatusArgs,
    CreateRMAArgs,
    EscalateArgs,
    EvalArgs,
    EvalRecord,
    LookupOrderArgs,
    Order,
    RMA,
    ReturnEvent,
    SearchOrdersArgs,
    Ticket,
    row_dict,
)

NON_RETURNABLE = {"final_sale", "perishable"}
ACTIVE_RMA_STATUSES = {"Label Issued", "In Transit", "Received", "Inspected", "Completed"}
RETURN_WINDOW = 30
DEFECT_WINDOW = 90
HIGH_VALUE = 500.0
ABUSE_LIMIT = 3
RESTOCK_PCT = 0.10

POLICY_CONFIG = {
    "return_window_days": RETURN_WINDOW,
    "defect_window_days": DEFECT_WINDOW,
    "high_value_threshold": HIGH_VALUE,
    "abuse_limit_30d": ABUSE_LIMIT,
    "restocking_fee_pct": int(RESTOCK_PCT * 100),
    "non_returnable_categories": sorted(NON_RETURNABLE),
}

# In-memory mirror kept in sync with DB EvalRecord for fast inspection & compatibility
EVAL_CACHE: dict = {}
_CURRENT_PHOTO: contextvars.ContextVar[str | None] = contextvars.ContextVar("current_photo", default=None)


def set_turn_photo(photo_data_url: str | None):
    return _CURRENT_PHOTO.set(photo_data_url)


def reset_turn_photo(token):
    _CURRENT_PHOTO.reset(token)


def _days(o: Order) -> int:
    return (now() - o.delivered_at).days


def log_event(
    db,
    order_id: str,
    actor: str,
    event_type: str,
    details: str,
    rma_id: str | None = None,
    ticket_id: str | None = None,
):
    db.add(
        ReturnEvent(
            order_id=order_id,
            rma_id=rma_id,
            ticket_id=ticket_id,
            actor=actor,
            event_type=event_type,
            details=details,
            created_at=now(),
        )
    )


def lookup_order(a: LookupOrderArgs) -> dict:
    with SessionLocal() as db:
        o = db.get(Order, a.order_id)
        if not o or (a.customer_email and o.customer_email.lower() != a.customer_email.strip().lower()):
            return {
                "found": False,
                "error": f"No order {a.order_id} found"
                + (" for that email address." if a.customer_email else "."),
            }
        d = row_dict(o)
        rma = db.query(RMA).filter(RMA.order_id == o.order_id).order_by(RMA.id.desc()).first()
        ticket = db.query(Ticket).filter(Ticket.order_id == o.order_id).order_by(Ticket.id.desc()).first()
        d.update(
            found=True,
            days_since_delivery=_days(o),
            active_rma=row_dict(rma) if rma else None,
            latest_ticket=row_dict(ticket) if ticket else None,
        )
        return d


def search_orders(a: SearchOrdersArgs) -> dict:
    q = f"%{a.query.strip()}%"
    with SessionLocal() as db:
        rows = (
            db.query(Order)
            .filter(
                or_(
                    Order.customer_email.ilike(q),
                    Order.customer_name.ilike(q),
                    Order.item_name.ilike(q),
                    Order.order_id.ilike(q),
                )
            )
            .order_by(Order.delivered_at.desc())
            .limit(10)
            .all()
        )
        return {
            "count": len(rows),
            "orders": [
                {
                    "order_id": o.order_id,
                    "customer_name": o.customer_name,
                    "customer_email": o.customer_email,
                    "item_name": o.item_name,
                    "category": o.category,
                    "price": o.price,
                    "days_since_delivery": _days(o),
                    "return_status": o.return_status,
                }
                for o in rows
            ],
        }


def evaluate_return_eligibility(a: EvalArgs) -> dict:
    with SessionLocal() as db:
        o = db.get(Order, a.order_id)
        if not o:
            return {"error": f"No order {a.order_id} found."}
        days = _days(o)
        recent = (
            db.query(func.count(RMA.id))
            .filter(
                RMA.customer_email == o.customer_email,
                RMA.status != "Cancelled",
                RMA.created_at >= now() - timedelta(days=30),
            )
            .scalar()
            or 0
        )
        active_rma = (
            db.query(RMA)
            .filter(RMA.order_id == o.order_id, RMA.status.in_(list(ACTIVE_RMA_STATUSES)))
            .first()
        )
        decision, reasons, allowed = "approved", [], ["refund", "exchange", "store_credit"]

        if active_rma or o.return_status in ACTIVE_RMA_STATUSES:
            decision = "rejected"
            reasons = [f"A return ({active_rma.rma_id if active_rma else o.return_status}) is already active for this order."]
            allowed = []
        elif o.category in NON_RETURNABLE:
            decision = "rejected"
            reasons = [f"Items in category '{o.category}' are non-returnable."]
            allowed = []
        elif days > RETURN_WINDOW and not (a.reason == "defective" and days <= DEFECT_WINDOW):
            decision = "rejected"
            allowed = []
            reasons = [
                f"Delivered {days} days ago; the return window is {RETURN_WINDOW} days "
                f"(defects are covered up to {DEFECT_WINDOW} days)."
            ]
        else:
            if days > RETURN_WINDOW:  # defective, 31-90 days: no cash refund
                allowed = ["exchange", "store_credit"]
                reasons.append(
                    f"Defect claim accepted outside the {RETURN_WINDOW}-day window "
                    f"({days} days); cash refund not available, exchange/store credit only."
                )
            if o.price > HIGH_VALUE:
                decision = "escalate"
                reasons.append(f"Order amount ${o.price:.2f} exceeds ${HIGH_VALUE:.0f}; manual review required.")
            if recent >= ABUSE_LIMIT:
                decision = "escalate"
                reasons.append(f"Customer has {recent} returns in the last 30 days (abuse/fraud check).")
            if decision == "escalate":
                allowed = []

        fee_applies = a.is_opened and a.reason == "changed_mind"
        if decision == "rejected":
            if not active_rma and o.return_status not in ACTIVE_RMA_STATUSES:
                o.return_status = "Rejected"
        elif decision == "approved":
            o.return_status = "Pending"

        fee_pct = int(RESTOCK_PCT * 100) if fee_applies and decision == "approved" else 0
        res = {
            "order_id": o.order_id,
            "decision": decision,
            "reasons": reasons,
            "allowed_resolutions": allowed,
            "days_since_delivery": days,
            "recent_returns_30d": recent,
            "price": o.price,
            "reason": a.reason,
            "is_opened": a.is_opened,
            "restocking_fee_pct": fee_pct,
            "next_step": {
                "approved": "Ask the customer for a resolution, then call create_rma_and_label.",
                "rejected": "Explain the rejection empathetically; do not create an RMA.",
                "escalate": "Call escalate_to_human; do not promise an outcome.",
            }[decision],
        }

        existing_eval = db.get(EvalRecord, o.order_id)
        if existing_eval:
            existing_eval.decision = decision
            existing_eval.reasons_json = json.dumps(reasons)
            existing_eval.allowed_resolutions_json = json.dumps(allowed)
            existing_eval.is_opened = a.is_opened
            existing_eval.reason = a.reason
            existing_eval.restocking_fee_pct = fee_pct
            existing_eval.days_since_delivery = days
            existing_eval.recent_returns_30d = recent
            existing_eval.price = o.price
            existing_eval.created_at = now()
        else:
            db.add(
                EvalRecord(
                    order_id=o.order_id,
                    decision=decision,
                    reasons_json=json.dumps(reasons),
                    allowed_resolutions_json=json.dumps(allowed),
                    is_opened=a.is_opened,
                    reason=a.reason,
                    restocking_fee_pct=fee_pct,
                    days_since_delivery=days,
                    recent_returns_30d=recent,
                    price=o.price,
                )
            )
        log_event(
            db,
            o.order_id,
            "policy_engine",
            f"eligibility_{decision}",
            f"Decision={decision.upper()} | reason={a.reason} | opened={a.is_opened}"
            + (f" | {'; '.join(reasons)}" if reasons else ""),
        )
        db.commit()
        EVAL_CACHE[o.order_id] = {**res, "is_opened": a.is_opened, "reason": a.reason}
        return res


def _get_eval_for_order(db, order_id: str) -> dict | None:
    ev = EVAL_CACHE.get(order_id)
    if ev:
        return ev
    rec = db.get(EvalRecord, order_id)
    if not rec:
        return None
    return {
        "order_id": rec.order_id,
        "decision": rec.decision,
        "reasons": json.loads(rec.reasons_json or "[]"),
        "allowed_resolutions": json.loads(rec.allowed_resolutions_json or "[]"),
        "is_opened": rec.is_opened,
        "reason": rec.reason,
        "restocking_fee_pct": rec.restocking_fee_pct,
        "days_since_delivery": rec.days_since_delivery,
        "recent_returns_30d": rec.recent_returns_30d,
        "price": rec.price,
    }


def _generate_rma_id(db) -> str:
    rma_id = f"RMA-{random.randint(1000, 9999)}"
    while db.query(RMA).filter_by(rma_id=rma_id).first():
        rma_id = f"RMA-{random.randint(1000, 9999)}"
    return rma_id


def create_rma_and_label(a: CreateRMAArgs) -> dict:
    with SessionLocal() as db:
        ev = _get_eval_for_order(db, a.order_id)
        if not ev or ev["decision"] != "approved":
            return {"error": "Order has not been approved by evaluate_return_eligibility; cannot create RMA."}
        if a.resolution_type not in ev["allowed_resolutions"]:
            return {"error": f"Resolution '{a.resolution_type}' not allowed. Allowed: {ev['allowed_resolutions']}"}
        o = db.get(Order, a.order_id)
        if not o:
            return {"error": f"No order {a.order_id} found."}

        fee_rate = RESTOCK_PCT if (ev["is_opened"] and a.reason == "changed_mind") else 0.0
        fee = round(o.price * fee_rate, 2)
        net_amount = round(o.price - fee, 2)
        rma_id = _generate_rma_id(db)
        tracking = f"1Z999AA101{rma_id.split('-')[1]}"
        label = f"/api/rmas/{rma_id}/label"
        photo = _CURRENT_PHOTO.get()

        db.add(
            RMA(
                rma_id=rma_id,
                order_id=o.order_id,
                customer_email=o.customer_email,
                resolution_type=a.resolution_type,
                reason=a.reason,
                is_opened=bool(ev["is_opened"]),
                amount=net_amount,
                restocking_fee=fee,
                status="Label Issued",
                tracking_number=tracking,
                carrier="UPS Ground Returns",
                label_url=label,
                notes=f"Auto-approved by agent ({a.reason}).",
                photo_data_url=photo,
            )
        )
        o.return_status = "Label Issued"
        rec = db.get(EvalRecord, o.order_id)
        if rec:
            db.delete(rec)
        log_event(
            db,
            o.order_id,
            "agent",
            "rma_created",
            f"Issued {rma_id} ({a.resolution_type}, net ${net_amount:.2f}, fee ${fee:.2f}, tracking {tracking})",
            rma_id=rma_id,
        )
        db.commit()
        EVAL_CACHE.pop(o.order_id, None)
        return {
            "rma_id": rma_id,
            "order_id": o.order_id,
            "resolution_type": a.resolution_type,
            "amount": net_amount,
            "restocking_fee": fee,
            "tracking_number": tracking,
            "carrier": "UPS Ground Returns",
            "label_url": label,
            "status": "Label Issued",
        }


def escalate_to_human(a: EscalateArgs) -> dict:
    with SessionLocal() as db:
        o = db.get(Order, a.order_id)
        if not o:
            return {"error": f"No order {a.order_id} found."}
        existing = (
            db.query(Ticket)
            .filter(Ticket.order_id == o.order_id, Ticket.status.in_(["Open", "In Review"]))
            .first()
        )
        photo = _CURRENT_PHOTO.get()
        if existing:
            if photo and not existing.photo_data_url:
                existing.photo_data_url = photo
                db.commit()
            return {
                "ticket_id": existing.ticket_id,
                "order_id": o.order_id,
                "priority": existing.priority,
                "status": existing.status,
            }
        tid = f"TKT-{random.randint(1000, 9999)}"
        while db.query(Ticket).filter_by(ticket_id=tid).first():
            tid = f"TKT-{random.randint(1000, 9999)}"
        db.add(
            Ticket(
                ticket_id=tid,
                order_id=o.order_id,
                customer_email=o.customer_email,
                priority="high",
                escalation_reason=a.escalation_reason,
                summary=a.summary,
                photo_data_url=photo,
            )
        )
        o.return_status = "Escalated to Human"
        log_event(
            db,
            o.order_id,
            "agent",
            "escalated_to_human",
            f"Opened {tid}: {a.escalation_reason}",
            ticket_id=tid,
        )
        db.commit()
        return {"ticket_id": tid, "order_id": o.order_id, "priority": "high", "status": "Open"}


def check_return_status(a: CheckStatusArgs) -> dict:
    if not a.order_id and not a.rma_id:
        return {"error": "Provide either order_id or rma_id to check return status."}
    with SessionLocal() as db:
        rma = None
        if a.rma_id:
            rma = db.query(RMA).filter(RMA.rma_id == a.rma_id).first()
            if not rma:
                return {"found": False, "error": f"No RMA {a.rma_id} found."}
            o = db.get(Order, rma.order_id)
        else:
            o = db.get(Order, a.order_id)
            if not o:
                return {"found": False, "error": f"No order {a.order_id} found."}
            rma = db.query(RMA).filter(RMA.order_id == o.order_id).order_by(RMA.id.desc()).first()
        ticket = db.query(Ticket).filter(Ticket.order_id == o.order_id).order_by(Ticket.id.desc()).first()
        events = (
            db.query(ReturnEvent)
            .filter(ReturnEvent.order_id == o.order_id)
            .order_by(ReturnEvent.id.desc())
            .limit(5)
            .all()
        )
        return {
            "found": True,
            "order_id": o.order_id,
            "item_name": o.item_name,
            "return_status": o.return_status or "No return initiated",
            "rma": row_dict(rma) if rma else None,
            "ticket": row_dict(ticket) if ticket else None,
            "recent_events": [row_dict(e) for e in events],
        }


def cancel_return_request(a: CancelReturnArgs) -> dict:
    with SessionLocal() as db:
        o = db.get(Order, a.order_id)
        if not o:
            return {"error": f"No order {a.order_id} found."}
        rma = (
            db.query(RMA)
            .filter(RMA.order_id == o.order_id, RMA.status != "Cancelled")
            .order_by(RMA.id.desc())
            .first()
        )
        ticket = (
            db.query(Ticket)
            .filter(Ticket.order_id == o.order_id, Ticket.status.in_(["Open", "In Review"]))
            .order_by(Ticket.id.desc())
            .first()
        )
        if rma and rma.status in {"In Transit", "Received", "Inspected", "Completed"}:
            return {
                "error": f"Cannot cancel {rma.rma_id} because its status is already '{rma.status}'."
            }
        if not rma and not ticket and o.return_status != "Pending":
            return {"error": f"Order {o.order_id} has no active return request to cancel."}

        cancelled_rma = None
        if rma:
            rma.status = "Cancelled"
            rma.updated_at = now()
            rma.notes = (rma.notes + f" | Cancelled: {a.reason}").strip(" |")
            cancelled_rma = rma.rma_id
        if ticket:
            ticket.status = "Resolved"
            ticket.resolved_at = now()
            ticket.resolution_notes = f"Cancelled by customer: {a.reason}"
        rec = db.get(EvalRecord, o.order_id)
        if rec:
            db.delete(rec)
        EVAL_CACHE.pop(o.order_id, None)
        o.return_status = "Cancelled"
        log_event(
            db,
            o.order_id,
            "customer",
            "return_cancelled",
            f"Return request cancelled ({a.reason})",
            rma_id=cancelled_rma,
            ticket_id=ticket.ticket_id if ticket else None,
        )
        db.commit()
        return {
            "order_id": o.order_id,
            "rma_id": cancelled_rma,
            "status": "Cancelled",
            "message": f"Return request for {o.order_id} has been cancelled.",
        }


REGISTRY = {
    "lookup_order": (LookupOrderArgs, lookup_order),
    "search_orders": (SearchOrdersArgs, search_orders),
    "evaluate_return_eligibility": (EvalArgs, evaluate_return_eligibility),
    "create_rma_and_label": (CreateRMAArgs, create_rma_and_label),
    "escalate_to_human": (EscalateArgs, escalate_to_human),
    "check_return_status": (CheckStatusArgs, check_return_status),
    "cancel_return_request": (CancelReturnArgs, cancel_return_request),
}


def run_tool(name: str, args: dict) -> dict:
    if name not in REGISTRY:
        return {"error": f"Unknown tool '{name}'."}
    model, fn = REGISTRY[name]
    try:
        return fn(model.model_validate(args))
    except ValidationError as e:
        return {
            "error": "Invalid arguments: "
            + "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors())
        }


_S = {"type": "string"}
_REASON = {"type": "string", "enum": ["defective", "damaged", "wrong_item", "changed_mind", "other"]}


def _decl(name, desc, props, req):
    return {
        "name": name,
        "description": desc,
        "parameters": {"type": "object", "properties": props, "required": req},
    }


DECLARATIONS = [
    _decl(
        "lookup_order",
        "Retrieve order details (purchase/delivery date, category, condition, price, active RMA/ticket).",
        {"order_id": _S, "customer_email": _S},
        ["order_id"],
    ),
    _decl(
        "search_orders",
        "Search orders by customer email, customer name, or item name when the customer did not provide an order_id.",
        {"query": _S},
        ["query"],
    ),
    _decl(
        "evaluate_return_eligibility",
        "Apply return policy to an order. Must be called before any approval, rejection, or RMA creation.",
        {"order_id": _S, "reason": _REASON, "is_opened": {"type": "boolean"}},
        ["order_id", "reason", "is_opened"],
    ),
    _decl(
        "create_rma_and_label",
        "Create an RMA and printable shipping label for an APPROVED return.",
        {
            "order_id": _S,
            "resolution_type": {"type": "string", "enum": ["refund", "exchange", "store_credit"]},
            "reason": _REASON,
        },
        ["order_id", "resolution_type", "reason"],
    ),
    _decl(
        "escalate_to_human",
        "Open a high-priority ticket for manual operations review.",
        {"order_id": _S, "escalation_reason": _S, "summary": _S},
        ["order_id", "escalation_reason", "summary"],
    ),
    _decl(
        "check_return_status",
        "Check live return/RMA status, tracking number, and escalation ticket status by order_id or rma_id.",
        {"order_id": _S, "rma_id": _S},
        [],
    ),
    _decl(
        "cancel_return_request",
        "Cancel an active return request if the item has not shipped yet (Label Issued, Pending, or Escalated).",
        {"order_id": _S, "reason": _S},
        ["order_id"],
    ),
]
