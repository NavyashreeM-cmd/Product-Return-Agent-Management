from datetime import datetime
from typing import Literal, Optional
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Boolean, Column, DateTime, Float, Integer, String, Text
from backend.database import Base, now

Reason = Literal["defective", "damaged", "wrong_item", "changed_mind", "other"]
Resolution = Literal["refund", "exchange", "store_credit"]
RMAStatus = Literal["Label Issued", "In Transit", "Received", "Inspected", "Completed", "Cancelled"]


class Order(Base):
    __tablename__ = "orders"
    order_id = Column(String, primary_key=True)
    customer_email = Column(String, index=True)
    customer_name = Column(String)
    tier = Column(String, default="standard")
    item_name = Column(String)
    sku = Column(String, default="SKU-GEN")
    category = Column(String)  # electronics | apparel | home | final_sale | perishable
    condition = Column(String, default="delivered")
    price = Column(Float)
    purchased_at = Column(DateTime)
    delivered_at = Column(DateTime)
    return_status = Column(String, nullable=True)


class RMA(Base):
    __tablename__ = "rmas"
    id = Column(Integer, primary_key=True, autoincrement=True)
    rma_id = Column(String, unique=True, index=True)
    order_id = Column(String, index=True)
    customer_email = Column(String, index=True)
    resolution_type = Column(String)
    reason = Column(String)
    is_opened = Column(Boolean, default=False)
    amount = Column(Float)
    restocking_fee = Column(Float, default=0.0)
    status = Column(String, default="Label Issued")
    tracking_number = Column(String, default="")
    carrier = Column(String, default="UPS Ground Returns")
    label_url = Column(String)
    notes = Column(Text, default="")
    photo_data_url = Column(Text, nullable=True)
    created_at = Column(DateTime, default=now)
    updated_at = Column(DateTime, default=now)


class Ticket(Base):
    __tablename__ = "tickets"
    id = Column(Integer, primary_key=True, autoincrement=True)
    ticket_id = Column(String, unique=True, index=True)
    order_id = Column(String, index=True)
    customer_email = Column(String, default="")
    priority = Column(String, default="high")
    escalation_reason = Column(String)
    summary = Column(Text)
    status = Column(String, default="Open")  # Open | In Review | Approved | Rejected | Resolved
    assigned_to = Column(String, default="Returns Ops Team")
    resolution_notes = Column(Text, default="")
    photo_data_url = Column(Text, nullable=True)
    created_at = Column(DateTime, default=now)
    resolved_at = Column(DateTime, nullable=True)


class ReturnEvent(Base):
    __tablename__ = "return_events"
    id = Column(Integer, primary_key=True, autoincrement=True)
    order_id = Column(String, index=True)
    rma_id = Column(String, nullable=True, index=True)
    ticket_id = Column(String, nullable=True, index=True)
    actor = Column(String, default="agent")  # agent | policy_engine | ops_admin | customer
    event_type = Column(String)
    details = Column(Text)
    created_at = Column(DateTime, default=now)


class EvalRecord(Base):
    __tablename__ = "eval_records"
    order_id = Column(String, primary_key=True)
    decision = Column(String)
    reasons_json = Column(Text)
    allowed_resolutions_json = Column(Text)
    is_opened = Column(Boolean, default=False)
    reason = Column(String)
    restocking_fee_pct = Column(Integer, default=0)
    days_since_delivery = Column(Integer, default=0)
    recent_returns_30d = Column(Integer, default=0)
    price = Column(Float, default=0.0)
    created_at = Column(DateTime, default=now)


class ChatSession(Base):
    __tablename__ = "chat_sessions"
    session_id = Column(String, primary_key=True)
    title = Column(String, default="New Return Inquiry")
    created_at = Column(DateTime, default=now)
    updated_at = Column(DateTime, default=now)


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(String, index=True)
    role = Column(String)  # user | bot
    content = Column(Text)
    actions_json = Column(Text, default="[]")
    photo_data_url = Column(Text, nullable=True)
    created_at = Column(DateTime, default=now)


def row_dict(obj) -> dict:
    return {
        c.name: (
            getattr(obj, c.name).isoformat()
            if isinstance(getattr(obj, c.name), datetime)
            else getattr(obj, c.name)
        )
        for c in obj.__table__.columns
    }


# ---------- Pydantic v2 tool argument schemas ----------
class _OrderArgs(BaseModel):
    order_id: str

    @field_validator("order_id")
    @classmethod
    def _norm(cls, v: str) -> str:
        return v.strip().upper()


class LookupOrderArgs(_OrderArgs):
    customer_email: Optional[str] = None


class SearchOrdersArgs(BaseModel):
    query: str = Field(..., min_length=1)


class EvalArgs(_OrderArgs):
    reason: Reason
    is_opened: bool


class CreateRMAArgs(_OrderArgs):
    resolution_type: Resolution
    reason: Reason


class EscalateArgs(_OrderArgs):
    escalation_reason: str
    summary: str


class CheckStatusArgs(BaseModel):
    order_id: Optional[str] = None
    rma_id: Optional[str] = None

    @field_validator("order_id", "rma_id")
    @classmethod
    def _norm_opt(cls, v: Optional[str]) -> Optional[str]:
        return v.strip().upper() if v else None


class CancelReturnArgs(_OrderArgs):
    reason: str = "Customer requested cancellation"


# ---------- API request schemas ----------
class OrderCreateIn(BaseModel):
    order_id: Optional[str] = None
    customer_name: str = Field(..., min_length=1)
    customer_email: str = Field(..., min_length=3)
    tier: Literal["standard", "silver", "gold", "platinum"] = "standard"
    item_name: str = Field(..., min_length=1)
    sku: str = "SKU-CUSTOM"
    category: Literal["electronics", "apparel", "home", "final_sale", "perishable"] = "electronics"
    price: float = Field(..., gt=0)
    days_since_delivery: int = Field(default=3, ge=0, le=365)


class RMAStatusUpdateIn(BaseModel):
    status: RMAStatus
    notes: Optional[str] = None


class TicketResolveIn(BaseModel):
    action: Literal["approve", "reject", "in_review"]
    resolution_type: Resolution = "refund"
    notes: str = ""


class GeminiConfigIn(BaseModel):
    api_key: str = ""
    model: str = "gemini-3.5-flash"
    persist_env: bool = False
