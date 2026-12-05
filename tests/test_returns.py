import base64
from fastapi.testclient import TestClient
import pytest
from backend.main import app
from backend.seed import seed
from backend import agent, tools


@pytest.fixture(autouse=True)
def reset_state(monkeypatch):
    monkeypatch.setattr(agent, "ONLINE", False)
    seed(force=True)
    agent.reset_sessions()
    tools.EVAL_CACHE.clear()
    yield


client = TestClient(app)


def _chat(sid: str, message: str, image_b64: str | None = None):
    res = client.post(
        "/api/chat",
        json={"session_id": sid, "message": message, "image_b64": image_b64, "image_mime": "image/png" if image_b64 else None},
    )
    assert res.status_code == 200, res.text
    return res.json()


def test_health_and_dashboard():
    h = client.get("/api/health").json()
    assert h["ok"] is True
    assert h["mode"] in ("offline-demo", "gemini")

    d = client.get("/api/dashboard").json()
    assert d["kpis"]["total_orders"] >= 10
    assert d["kpis"]["active_rmas"] >= 4
    assert "policy" in d


def test_all_core_return_policies():
    # ORD-101: valid unopened refund
    r1 = _chat("s1", "I want to return ORD-101, I changed my mind. It's unopened. Refund please.")
    assert "RMA-" in r1["reply"]
    assert "79.99" in r1["reply"]

    # ORD-102: expired 45 days
    r2 = _chat("s2", "Please return ORD-102, I changed my mind.")
    assert "45 days" in r2["reply"]

    # ORD-103: final_sale
    r3 = _chat("s3", "Return ORD-103 for a refund, changed my mind.")
    assert "non-returnable" in r3["reply"].lower()

    # ORD-104: high value > $500 -> escalated
    r4 = _chat("s4", "Return ORD-104, I changed my mind.")
    assert "TKT-" in r4["reply"]

    # ORD-105: defect at 60 days -> exchange allowed
    r5 = _chat("s5", "ORD-105 blender stopped working, I'd like an exchange.")
    assert "RMA-" in r5["reply"]
    assert "exchange" in r5["reply"].lower()

    # ORD-106: perishable -> rejected
    r6 = _chat("s6", "Return ORD-106, I don't want it.")
    assert "non-returnable" in r6["reply"].lower()

    # ORD-107: opened changed_mind -> 10% restocking fee -> $76.50
    r7 = _chat("s7", "Return ORD-107, I changed my mind. I opened them. Refund please.")
    assert "RMA-" in r7["reply"]
    assert "76.50" in r7["reply"]
    assert "10%" in r7["reply"]

    # ORD-108: abuse check (3 returns in last 30d) -> escalated
    r8 = _chat("s8", "Return ORD-108, I changed my mind.")
    assert "TKT-" in r8["reply"]


def test_multi_turn_and_cancellation():
    # Turn 1: minimal prompt without reason
    t1 = _chat("multi1", "I want to return ORD-110")
    assert "why" in t1["reply"].lower()

    # Turn 2: defective + photo attached, no resolution yet
    fake_png = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()
    t2 = _chat("multi1", "It arrived defective and the box was opened", image_b64=fake_png)
    assert "eligible" in t2["reply"].lower() or "resolution" in t2["reply"].lower()

    # Turn 3: choose store credit -> creates RMA with attached photo
    t3 = _chat("multi1", "Store credit please")
    assert "RMA-" in t3["reply"]

    detail = client.get("/api/orders/ORD-110").json()
    assert len(detail["rmas"]) == 1
    rma_id = detail["rmas"][0]["rma_id"]
    assert detail["rmas"][0]["photo_data_url"].startswith("data:image/png;base64,")

    # Turn 4: check status by RMA ID
    t4 = _chat("multi2", f"What is the status of {rma_id}?")
    assert rma_id in t4["reply"]
    assert "Label Issued" in t4["reply"]

    # Turn 5: cancel return
    t5 = _chat("multi1", "Actually cancel the return for ORD-110")
    assert "cancelled" in t5["reply"].lower()
    detail_after = client.get("/api/orders/ORD-110").json()
    assert detail_after["order"]["return_status"] == "Cancelled"
    assert detail_after["rmas"][0]["status"] == "Cancelled"


def test_ops_lifecycle_and_ticket_resolution():
    # Create custom order
    created = client.post(
        "/api/orders",
        json={
            "customer_name": "Test User",
            "customer_email": "test@example.com",
            "tier": "gold",
            "item_name": "Mechanical Keyboard",
            "sku": "SKU-KB-1",
            "category": "electronics",
            "price": 150.0,
            "days_since_delivery": 2,
        },
    )
    assert created.status_code == 200
    oid = created.json()["order"]["order_id"]

    # Trigger return via chat
    r = _chat("custom1", f"Return {oid}, changed mind, unopened, refund please.")
    assert "RMA-" in r["reply"]
    rma_id = client.get(f"/api/orders/{oid}").json()["rmas"][0]["rma_id"]

    # Printable label HTML
    lbl = client.get(f"/api/rmas/{rma_id}/label")
    assert lbl.status_code == 200
    assert rma_id in lbl.text
    assert "<svg" in lbl.text

    # Lifecycle progression
    for next_st in ("In Transit", "Received", "Inspected", "Completed"):
        res = client.patch(f"/api/rmas/{rma_id}/status", json={"status": next_st})
        assert res.status_code == 200
        assert res.json()["rma"]["status"] == next_st

    assert client.get(f"/api/orders/{oid}").json()["order"]["return_status"] == "Refunded"

    # Invalid transition after Completed
    bad = client.patch(f"/api/rmas/{rma_id}/status", json={"status": "Cancelled"})
    assert bad.status_code == 400

    # Escalate ORD-104 and resolve via Ops API
    _chat("esc1", "Return ORD-104, I changed my mind.")
    tickets = client.get("/api/dashboard").json()["tickets"]
    tid = tickets[0]["ticket_id"]

    rev = client.post(f"/api/tickets/{tid}/resolve", json={"action": "in_review", "notes": "Checking serial"})
    assert rev.status_code == 200
    assert rev.json()["ticket"]["status"] == "In Review"

    app_res = client.post(
        f"/api/tickets/{tid}/resolve",
        json={"action": "approve", "resolution_type": "store_credit", "notes": "Gold tier exception"},
    )
    assert app_res.status_code == 200
    assert app_res.json()["ticket"]["status"] == "Approved"
    assert app_res.json()["rma"]["rma_id"].startswith("RMA-")
    assert client.get("/api/orders/ORD-104").json()["order"]["return_status"] == "Label Issued"


def test_exports_and_sessions():
    _chat("sess-a", "Return ORD-101, changed mind, unopened, refund please.")
    sessions = client.get("/api/sessions").json()["sessions"]
    assert any(s["session_id"] == "sess-a" for s in sessions)
    hist = client.get("/api/sessions/sess-a").json()["messages"]
    assert len(hist) == 2

    csv_rmas = client.get("/api/export/rmas.csv")
    assert csv_rmas.status_code == 200
    assert "rma_id,order_id" in csv_rmas.text

    csv_orders = client.get("/api/export/orders.csv")
    assert csv_orders.status_code == 200
    assert "order_id,customer_name" in csv_orders.text


def test_policy_guards_direct():
    # Cannot evaluate before lookup_order
    out = agent.policy_and_tool_executor(
        {
            "contents": [],
            "pending": [{"name": "evaluate_return_eligibility", "args": {"order_id": "ORD-101", "reason": "changed_mind", "is_opened": False}}],
            "memo": agent._new_memo(),
            "steps": 0,
            "actions": [],
            "reply": "",
            "called": [],
            "text": "",
        }
    )
    assert any("Policy guard" in a for a in out["actions"])

    # Cannot create RMA without prior approval
    memo = agent._new_memo()
    memo["lookups"].add("ORD-101")
    out2 = agent.policy_and_tool_executor(
        {
            "contents": [],
            "pending": [{"name": "create_rma_and_label", "args": {"order_id": "ORD-101", "resolution_type": "refund", "reason": "changed_mind"}}],
            "memo": memo,
            "steps": 0,
            "actions": [],
            "reply": "",
            "called": [],
            "text": "",
        }
    )
    assert any("Policy guard" in a for a in out2["actions"])


def test_gemini_online_loop_mocked(monkeypatch):
    from types import SimpleNamespace
    from google.genai import types

    calls_seen = []

    class FakeModels:
        def generate_content(self, model, contents, config):
            calls_seen.append(len(contents))
            if len(calls_seen) == 1:
                fc = SimpleNamespace(name="lookup_order", args={"order_id": "ORD-104"})
                return SimpleNamespace(
                    candidates=[SimpleNamespace(content=types.Content(role="model", parts=[types.Part.from_function_call(name="lookup_order", args={"order_id": "ORD-104"})]))],
                    function_calls=[fc],
                    text="",
                )
            if len(calls_seen) == 2:
                fc = SimpleNamespace(name="evaluate_return_eligibility", args={"order_id": "ORD-104", "reason": "changed_mind", "is_opened": False})
                return SimpleNamespace(
                    candidates=[SimpleNamespace(content=types.Content(role="model", parts=[types.Part.from_function_call(name="evaluate_return_eligibility", args={"order_id": "ORD-104", "reason": "changed_mind", "is_opened": False})]))],
                    function_calls=[fc],
                    text="",
                )
            return SimpleNamespace(
                candidates=[SimpleNamespace(content=types.Content(role="model", parts=[types.Part.from_text(text="Escalated to a specialist.")]))],
                function_calls=[],
                text="Escalated to a specialist.",
            )

    monkeypatch.setattr(agent, "_client", SimpleNamespace(models=FakeModels()))
    monkeypatch.setattr(agent, "ONLINE", True)

    res = _chat("gem1", "Please return ORD-104, changed mind")
    assert res["mode"] == "gemini"
    assert "specialist" in res["reply"].lower()
    assert any("Escalated to human ops" in a for a in res["actions"])


def test_frontend_assets_served():
    for path, needle in [
        ("/", "ReturnFlow AI"),
        ("/styles.css", "--bg"),
        ("/app.js", "loadDashboard"),
        ("/api/rmas/RMA-8820/label", "RMA-8820"),
    ]:
        r = client.get(path)
        assert r.status_code == 200
        assert needle in r.text
