from contextlib import asynccontextmanager
import csv
from datetime import timedelta
import html
import io
import json
from pathlib import Path
import random
from typing import Optional
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from backend import agent, tools
from backend.database import SessionLocal, init_db, now
from backend.models import (
    ChatMessage,
    ChatSession,
    GeminiConfigIn,
    Order,
    OrderCreateIn,
    RMA,
    RMAStatusUpdateIn,
    ReturnEvent,
    Ticket,
    TicketResolveIn,
    row_dict,
)
from backend.seed import seed

VALID_RMA_TRANSITIONS = {
    "Label Issued": {"In Transit", "Received", "Cancelled"},
    "In Transit": {"Received", "Inspected", "Completed"},
    "Received": {"Inspected", "Completed"},
    "Inspected": {"Completed", "Cancelled"},
    "Completed": set(),
    "Cancelled": set(),
}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    seed(force=False)
    yield


app = FastAPI(title="ReturnFlow AI — Agentic Returns & Refunds", lifespan=lifespan)


class ChatIn(BaseModel):
    session_id: str
    message: str
    image_b64: Optional[str] = None
    image_mime: Optional[str] = None


@app.get("/api/health")
def health():
    return {"ok": True, **agent.get_agent_status()}


@app.get("/api/settings/gemini")
def get_gemini_settings():
    return agent.get_agent_status()


@app.post("/api/settings/gemini")
def update_gemini_settings(body: GeminiConfigIn):
    res = agent.configure_gemini(body.api_key, body.model, body.persist_env)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error", "Failed to configure Gemini API"))
    return res


@app.post("/api/chat")
def chat(body: ChatIn):
    if not body.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty")
    return agent.run_turn(body.session_id, body.message, body.image_b64, body.image_mime)


@app.get("/api/sessions")
def list_sessions():
    with SessionLocal() as db:
        rows = db.query(ChatSession).order_by(ChatSession.updated_at.desc()).limit(30).all()
        return {"sessions": [row_dict(s) for s in rows]}


@app.get("/api/sessions/{session_id}")
def get_session_messages(session_id: str):
    with SessionLocal() as db:
        msgs = (
            db.query(ChatMessage)
            .filter(ChatMessage.session_id == session_id)
            .order_by(ChatMessage.id.asc())
            .all()
        )
        out = []
        for m in msgs:
            d = row_dict(m)
            d["actions"] = json.loads(d.pop("actions_json", "[]") or "[]")
            out.append(d)
        return {"session_id": session_id, "messages": out}


@app.delete("/api/sessions/{session_id}")
def delete_session(session_id: str):
    agent.SESSIONS.pop(session_id, None)
    with SessionLocal() as db:
        db.query(ChatMessage).filter(ChatMessage.session_id == session_id).delete()
        db.query(ChatSession).filter(ChatSession.session_id == session_id).delete()
        db.commit()
    return {"ok": True}


@app.get("/api/dashboard")
def dashboard():
    with SessionLocal() as db:
        all_rmas = db.query(RMA).order_by(RMA.created_at.desc()).all()
        latest_rma_by_order = {}
        for r in reversed(all_rmas):  # ascending by created_at so latest wins
            latest_rma_by_order[r.order_id] = r

        orders_list = db.query(Order).order_by(Order.order_id).all()
        orders = []
        for o in orders_list:
            d = row_dict(o)
            r = latest_rma_by_order.get(o.order_id)
            d.update(
                days_since_delivery=(now() - o.delivered_at).days,
                rma_id=r.rma_id if r else None,
                rma_status=r.status if r else None,
                refund_amount=r.amount if r else None,
                resolution_type=r.resolution_type if r else None,
            )
            orders.append(d)

        order_map = {o.order_id: o for o in orders_list}
        rmas = []
        for r in all_rmas:
            d = row_dict(r)
            ord_obj = order_map.get(r.order_id)
            d["item_name"] = ord_obj.item_name if ord_obj else ""
            d["customer_name"] = ord_obj.customer_name if ord_obj else ""
            d["order_price"] = ord_obj.price if ord_obj else r.amount
            rmas.append(d)

        tickets = []
        for t in db.query(Ticket).order_by(Ticket.id.desc()).all():
            d = row_dict(t)
            ord_obj = order_map.get(t.order_id)
            d["item_name"] = ord_obj.item_name if ord_obj else ""
            d["customer_name"] = ord_obj.customer_name if ord_obj else ""
            d["price"] = ord_obj.price if ord_obj else 0.0
            tickets.append(d)

        events = [row_dict(e) for e in db.query(ReturnEvent).order_by(ReturnEvent.id.desc()).limit(60).all()]

        active_rmas = [r for r in all_rmas if r.status != "Cancelled"]
        completed_rmas = [r for r in all_rmas if r.status == "Completed"]
        open_tickets = [t for t in tickets if t["status"] in ("Open", "In Review")]
        total_refund_value = round(sum(r.amount for r in active_rmas), 2)
        completed_value = round(sum(r.amount for r in completed_rmas), 2)

        kpis = {
            "total_orders": len(orders_list),
            "active_rmas": len(active_rmas),
            "open_escalations": len(open_tickets),
            "total_return_value": total_refund_value,
            "completed_refund_value": completed_value,
            "rejected_orders": sum(1 for o in orders_list if o.return_status == "Rejected"),
        }
        status_info = agent.get_agent_status()
        return {
            "orders": orders,
            "rmas": rmas,
            "tickets": tickets,
            "events": events,
            "kpis": kpis,
            "policy": tools.POLICY_CONFIG,
            **status_info,
        }


@app.post("/api/orders")
def create_order(body: OrderCreateIn):
    with SessionLocal() as db:
        oid = (body.order_id or "").strip().upper()
        if not oid:
            nums = []
            for o in db.query(Order.order_id).all():
                if o[0].startswith("ORD-") and o[0][4:].isdigit():
                    nums.append(int(o[0][4:]))
            oid = f"ORD-{max(nums, default=110) + 1}"
        if db.get(Order, oid):
            raise HTTPException(status_code=409, detail=f"Order {oid} already exists")
        order = Order(
            order_id=oid,
            customer_email=body.customer_email.strip().lower(),
            customer_name=body.customer_name.strip(),
            tier=body.tier,
            item_name=body.item_name.strip(),
            sku=body.sku.strip() or "SKU-CUSTOM",
            category=body.category,
            condition="delivered",
            price=round(body.price, 2),
            purchased_at=now() - timedelta(days=body.days_since_delivery + 3),
            delivered_at=now() - timedelta(days=body.days_since_delivery),
            return_status=None,
        )
        db.add(order)
        tools.log_event(
            db,
            oid,
            "ops_admin",
            "order_created",
            f"Created order {oid} for {order.customer_name} ({order.item_name}, ${order.price:.2f})",
        )
        db.commit()
        return {"ok": True, "order": row_dict(order)}


@app.get("/api/orders/{order_id}")
def get_order_detail(order_id: str):
    oid = order_id.strip().upper()
    with SessionLocal() as db:
        o = db.get(Order, oid)
        if not o:
            raise HTTPException(status_code=404, detail=f"Order {oid} not found")
        rmas = [row_dict(r) for r in db.query(RMA).filter(RMA.order_id == oid).order_by(RMA.id.desc()).all()]
        tickets = [row_dict(t) for t in db.query(Ticket).filter(Ticket.order_id == oid).order_by(Ticket.id.desc()).all()]
        events = [row_dict(e) for e in db.query(ReturnEvent).filter(ReturnEvent.order_id == oid).order_by(ReturnEvent.id.desc()).all()]
        d = row_dict(o)
        d["days_since_delivery"] = (now() - o.delivered_at).days
        return {"order": d, "rmas": rmas, "tickets": tickets, "events": events}


@app.patch("/api/rmas/{rma_id}/status")
def update_rma_status(rma_id: str, body: RMAStatusUpdateIn):
    rid = rma_id.strip().upper()
    with SessionLocal() as db:
        rma = db.query(RMA).filter(RMA.rma_id == rid).first()
        if not rma:
            raise HTTPException(status_code=404, detail=f"RMA {rid} not found")
        allowed = VALID_RMA_TRANSITIONS.get(rma.status, set())
        if body.status != rma.status and body.status not in allowed:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot transition RMA from '{rma.status}' to '{body.status}'. Allowed: {sorted(allowed)}",
            )
        prev = rma.status
        rma.status = body.status
        rma.updated_at = now()
        if body.notes:
            rma.notes = (rma.notes + f" | {body.notes}").strip(" |")

        order = db.get(Order, rma.order_id)
        if order:
            if body.status == "Completed":
                order.return_status = {
                    "refund": "Refunded",
                    "exchange": "Exchanged",
                    "store_credit": "Store Credit Issued",
                }.get(rma.resolution_type, "Completed")
            else:
                order.return_status = body.status

        tools.log_event(
            db,
            rma.order_id,
            "ops_admin",
            "rma_status_updated",
            f"RMA {rid} moved {prev} -> {body.status}" + (f" ({body.notes})" if body.notes else ""),
            rma_id=rid,
        )
        db.commit()
        return {"ok": True, "rma": row_dict(rma)}


@app.post("/api/tickets/{ticket_id}/resolve")
def resolve_ticket(ticket_id: str, body: TicketResolveIn):
    tid = ticket_id.strip().upper()
    with SessionLocal() as db:
        t = db.query(Ticket).filter(Ticket.ticket_id == tid).first()
        if not t:
            raise HTTPException(status_code=404, detail=f"Ticket {tid} not found")
        order = db.get(Order, t.order_id)
        if not order:
            raise HTTPException(status_code=404, detail=f"Order {t.order_id} not found")

        if body.action == "in_review":
            t.status = "In Review"
            if body.notes:
                t.resolution_notes = body.notes
            tools.log_event(
                db,
                order.order_id,
                "ops_admin",
                "ticket_in_review",
                f"Ticket {tid} marked In Review" + (f": {body.notes}" if body.notes else ""),
                ticket_id=tid,
            )
            db.commit()
            return {"ok": True, "ticket": row_dict(t)}

        if body.action == "reject":
            t.status = "Rejected"
            t.resolved_at = now()
            t.resolution_notes = body.notes or "Rejected after specialist review."
            order.return_status = "Rejected"
            tools.log_event(
                db,
                order.order_id,
                "ops_admin",
                "ticket_rejected",
                f"Ticket {tid} rejected: {t.resolution_notes}",
                ticket_id=tid,
            )
            db.commit()
            return {"ok": True, "ticket": row_dict(t)}

        # Approve -> generate RMA + shipping label
        rma_id = f"RMA-{random.randint(1000, 9999)}"
        while db.query(RMA).filter_by(rma_id=rma_id).first():
            rma_id = f"RMA-{random.randint(1000, 9999)}"
        tracking = f"1Z999AA101{rma_id.split('-')[1]}"
        rma = RMA(
            rma_id=rma_id,
            order_id=order.order_id,
            customer_email=order.customer_email,
            resolution_type=body.resolution_type,
            reason="manual_override",
            is_opened=False,
            amount=round(order.price, 2),
            restocking_fee=0.0,
            status="Label Issued",
            tracking_number=tracking,
            carrier="UPS Ground Returns",
            label_url=f"/api/rmas/{rma_id}/label",
            notes=f"Approved via {tid}. {body.notes}".strip(),
            photo_data_url=t.photo_data_url,
        )
        db.add(rma)
        t.status = "Approved"
        t.resolved_at = now()
        t.resolution_notes = body.notes or f"Approved ({body.resolution_type}); issued {rma_id}."
        order.return_status = "Label Issued"
        tools.log_event(
            db,
            order.order_id,
            "ops_admin",
            "ticket_approved",
            f"Approved {tid} -> issued {rma_id} ({body.resolution_type}, ${order.price:.2f})",
            rma_id=rma_id,
            ticket_id=tid,
        )
        db.commit()
        return {"ok": True, "ticket": row_dict(t), "rma": row_dict(rma)}


@app.get("/api/rmas/{rma_id}/label", response_class=HTMLResponse)
def printable_label(rma_id: str):
    rid = rma_id.strip().upper()
    with SessionLocal() as db:
        rma = db.query(RMA).filter(RMA.rma_id == rid).first()
        if not rma:
            raise HTTPException(status_code=404, detail=f"RMA {rid} not found")
        order = db.get(Order, rma.order_id)
        cust_name = html.escape(order.customer_name if order else rma.customer_email)
        item_name = html.escape(order.item_name if order else rma.order_id)
        sku = html.escape(order.sku if order else "SKU-GEN")
        tracking = html.escape(rma.tracking_number or f"1Z999AA101{rid}")
        carrier = html.escape(rma.carrier or "UPS Ground Returns")
        # Deterministic visual barcode bars
        bars = []
        seed_str = rid + tracking
        x = 10
        for ch in seed_str * 2:
            w = 2 + (ord(ch) % 4)
            bars.append(f'<rect x="{x}" y="8" width="{w}" height="52" fill="#111"/>')
            x += w + 2 + (ord(ch) % 2)
        svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="{x + 10}" height="68" viewBox="0 0 {x + 10} 68">{"".join(bars)}</svg>'
        doc = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><title>Return Label {html.escape(rid)}</title>
<style>
body{{font-family:system-ui,-apple-system,sans-serif;background:#f3f4f6;margin:0;padding:32px;color:#111}}
.sheet{{max-width:620px;margin:0 auto;background:#fff;border:2px solid #111;border-radius:8px;padding:24px}}
.row{{display:flex;justify-content:space-between;gap:16px;border-bottom:2px solid #111;padding-bottom:14px;margin-bottom:14px}}
.big{{font-size:28px;font-weight:800;letter-spacing:1px}}
.meta{{font-size:13px;line-height:1.5}}
.box{{border:1px solid #d1d5db;border-radius:6px;padding:12px;margin:12px 0;background:#f9fafb}}
.barcode{{text-align:center;padding:12px;border-top:2px dashed #111;margin-top:16px}}
.actions{{text-align:center;margin-top:18px}}
button{{background:#111;color:#fff;border:0;padding:10px 20px;border-radius:6px;font-weight:600;cursor:pointer}}
@media print{{body{{background:#fff;padding:0}}.actions{{display:none}}}}
</style></head><body>
<div class="sheet">
  <div class="row">
    <div><div class="big">{carrier}</div><div class="meta">PREPAID RETURN MERCHANDISE AUTHORIZATION</div></div>
    <div style="text-align:right"><div class="big">{html.escape(rid)}</div><div class="meta">Status: {html.escape(rma.status)}</div></div>
  </div>
  <div class="row" style="border-bottom:1px solid #d1d5db">
    <div class="meta"><strong>FROM:</strong><br>{cust_name}<br>{html.escape(rma.customer_email)}</div>
    <div class="meta"><strong>TO (RETURNS CENTER):</strong><br>ReturnFlow Fulfillment Hub #04<br>450 Logistics Pkwy, Dock B<br>Columbus, OH 43215</div>
  </div>
  <div class="box meta">
    <strong>Order:</strong> {html.escape(rma.order_id)} &nbsp;|&nbsp; <strong>SKU:</strong> {sku}<br>
    <strong>Item:</strong> {item_name}<br>
    <strong>Resolution:</strong> {html.escape(rma.resolution_type.replace('_', ' ').title())} (${rma.amount:.2f}) &nbsp;|&nbsp;
    <strong>Reason:</strong> {html.escape(rma.reason.replace('_', ' '))}
  </div>
  <div class="barcode">
    {svg}
    <div style="font-family:monospace;font-size:14px;margin-top:6px;font-weight:700">{tracking}</div>
  </div>
</div>
<div class="actions"><button onclick="window.print()">Print Shipping Label</button></div>
</body></html>"""
        return HTMLResponse(content=doc)


@app.get("/api/export/{kind}.csv")
def export_csv(kind: str):
    buf = io.StringIO()
    w = csv.writer(buf)
    with SessionLocal() as db:
        if kind == "rmas":
            w.writerow(["rma_id", "order_id", "customer_email", "resolution_type", "reason", "amount", "restocking_fee", "status", "tracking_number", "created_at"])
            for r in db.query(RMA).order_by(RMA.id.desc()).all():
                w.writerow([r.rma_id, r.order_id, r.customer_email, r.resolution_type, r.reason, r.amount, r.restocking_fee, r.status, r.tracking_number, r.created_at.isoformat()])
        elif kind == "orders":
            w.writerow(["order_id", "customer_name", "customer_email", "tier", "item_name", "category", "price", "delivered_at", "return_status"])
            for o in db.query(Order).order_by(Order.order_id).all():
                w.writerow([o.order_id, o.customer_name, o.customer_email, o.tier, o.item_name, o.category, o.price, o.delivered_at.isoformat(), o.return_status or ""])
        else:
            raise HTTPException(status_code=404, detail="Unknown export type; use 'rmas' or 'orders'")
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={kind}_export.csv"},
    )


@app.post("/api/reset")
def reset():
    seed(force=True)
    agent.reset_sessions()
    tools.EVAL_CACHE.clear()
    return {"ok": True}


app.mount("/", StaticFiles(directory=Path(__file__).resolve().parent.parent / "frontend", html=True), name="ui")
