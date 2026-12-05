"""LangGraph workflow: agent_reason -> policy_and_tool_executor -> human_escalation_check -> (loop)."""
import base64
import json
import os
import re
from typing import TypedDict
from dotenv import load_dotenv
from langgraph.graph import END, START, StateGraph
from backend.database import ENV_PATH, SessionLocal, now
from backend.models import ChatMessage, ChatSession
from backend.tools import (
    DECLARATIONS,
    reset_turn_photo,
    run_tool,
    set_turn_photo,
)

load_dotenv(ENV_PATH)
API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
MAX_STEPS = int(os.getenv("MAX_AGENT_STEPS", "8"))
ONLINE = False
_client = None

try:
    from google import genai
    from google.genai import types
    _GENAI_AVAILABLE = True
except ImportError:  # pragma: no cover
    genai = None
    types = None
    _GENAI_AVAILABLE = False


def _init_client():
    global ONLINE, _client
    if API_KEY and _GENAI_AVAILABLE:
        _client = genai.Client(api_key=API_KEY)
        ONLINE = True
    else:
        _client = None
        ONLINE = False


_init_client()


def get_agent_status() -> dict:
    masked = ""
    if API_KEY:
        masked = f"{API_KEY[:4]}...{API_KEY[-4:]}" if len(API_KEY) >= 10 else "****"
    return {
        "mode": "gemini" if ONLINE else "offline-demo",
        "model": MODEL,
        "has_api_key": bool(API_KEY),
        "masked_key": masked,
        "max_steps": MAX_STEPS,
    }


def _persist_env_values(api_key: str, model: str):
    lines = []
    if ENV_PATH.exists():
        lines = ENV_PATH.read_text(encoding="utf-8").splitlines()
    updated = {}
    order = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            order.append(("raw", line))
            continue
        k, v = line.split("=", 1)
        k_clean = k.strip()
        updated[k_clean] = v
        order.append(("kv", k_clean))

    updated["GEMINI_API_KEY"] = api_key
    updated["GEMINI_MODEL"] = model
    if "GEMINI_API_KEY" not in [k for t, k in order if t == "kv"]:
        order.append(("kv", "GEMINI_API_KEY"))
    if "GEMINI_MODEL" not in [k for t, k in order if t == "kv"]:
        order.append(("kv", "GEMINI_MODEL"))

    out_lines = [
        item if kind == "raw" else f"{item}={updated[item]}"
        for kind, item in order
    ]
    ENV_PATH.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


def configure_gemini(api_key: str, model: str | None = None, persist_env: bool = False) -> dict:
    global API_KEY, MODEL
    clean_key = (api_key or "").strip()
    target_model = (model or MODEL or "gemini-2.5-flash").strip()

    if clean_key:
        if not _GENAI_AVAILABLE:
            return {"ok": False, "error": "google-genai package is not installed.", **get_agent_status()}
        try:
            test_client = genai.Client(api_key=clean_key)
            # Lightweight verification call
            test_client.models.generate_content(
                model=target_model,
                contents="Reply with OK.",
                config=types.GenerateContentConfig(max_output_tokens=8),
            )
        except Exception as e:
            return {"ok": False, "error": f"Gemini API validation failed: {e}", **get_agent_status()}

    API_KEY = clean_key
    MODEL = target_model
    _init_client()
    if persist_env:
        _persist_env_values(API_KEY, MODEL)
    return {"ok": True, **get_agent_status()}


SYSTEM_PROMPT = """You are the Returns & Refunds Assistant for an online retailer.
STRICT RULES:
1. VERIFY BEFORE ACTING: never approve, reject, or promise a refund/exchange/credit without first calling
   lookup_order (or search_orders if the customer didn't provide an order ID) and then evaluate_return_eligibility.
   Only call create_rma_and_label after the policy check returned decision "approved" AND the customer has chosen
   a resolution among allowed_resolutions.
   If the decision is "escalate", call escalate_to_human and tell the customer a specialist will follow up.
2. STATUS & CANCELLATIONS: if a customer asks about an existing return or RMA, call check_return_status.
   If a customer asks to cancel an active return before shipping, call cancel_return_request.
3. EMPATHETIC & POLICY-GROUNDED: acknowledge frustration when an item arrived damaged, defective or wrong.
   If a defect photo was attached, inspect it and reference what you observe in your summary.
   Explain every decision transparently, including the 30-day window, 90-day defect coverage and any
   10% restocking fee (opened items returned for "changed_mind"). If a cash refund is not allowed, offer
   the allowed exchange / store credit alternatives.
4. ZERO HALLUCINATIONS: never invent order IDs, RMA numbers, ticket numbers, label links, amounts or
   policy exceptions. Quote only values returned by tools. If the order ID is missing and search_orders
   doesn't find a single clear match, ask for it.
Ask whether the item was opened if it is unclear and relevant. Keep replies concise and friendly."""

LIMIT_MSG = (
    "I've hit my automated processing limit for this request, so I've passed it to a human "
    "specialist who will follow up with you."
)


class State(TypedDict):
    contents: list
    pending: list
    memo: dict
    steps: int
    actions: list
    reply: str
    called: list
    text: str


def _new_memo():
    return {
        "lookups": set(),
        "evals": {},
        "rmas": {},
        "escalated": set(),
        "tickets": {},
        "last_order": None,
        "last_search": None,
        "last_status": None,
        "last_cancel": None,
        "last_lookup_error": None,
        "last_tool_error": None,
    }


# ---------------- node 1: reasoning ----------------
def agent_reason(s: State) -> dict:
    steps = s["steps"] + 1
    if steps > MAX_STEPS:
        return {"steps": steps, "pending": [], "reply": s["reply"] or LIMIT_MSG}
    if not ONLINE:
        return {"steps": steps, **_offline_reason(s)}
    try:
        cfg = types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT,
            temperature=0.2,
            tools=[types.Tool(function_declarations=DECLARATIONS)],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        resp = _client.models.generate_content(model=MODEL, contents=s["contents"], config=cfg)
        if not resp.candidates or not resp.candidates[0].content:
            return {"steps": steps, "pending": [], "reply": "Sorry, I couldn't generate a response. Please rephrase."}
        s["contents"].append(resp.candidates[0].content)
        calls = [{"name": fc.name, "args": dict(fc.args or {})} for fc in (resp.function_calls or [])]
        return {"steps": steps, "pending": calls, "reply": "" if calls else (resp.text or "").strip()}
    except Exception as e:
        return {"steps": steps, "pending": [], "reply": f"Gemini API error: {e}"}


# ---------------- node 2: policy guard + tool execution ----------------
def _guard(name, args, memo):
    oid = str(args.get("order_id", "")).strip().upper()
    if name in ("evaluate_return_eligibility", "create_rma_and_label") and oid not in memo["lookups"]:
        return {"error": "Policy guard: call lookup_order for this order first."}
    if name == "create_rma_and_label":
        ev = memo["evals"].get(oid)
        if not ev or ev["decision"] != "approved":
            return {"error": "Policy guard: order is not approved by evaluate_return_eligibility."}
    return None


def _describe(name, res):
    if "error" in res:
        return f"Tool {name} returned: {res['error']}"
    if name == "lookup_order":
        return f"Verified Order #{res['order_id']} ({res['item_name']}, ${res['price']:.2f})"
    if name == "search_orders":
        return f"Searched orders: {res['count']} match(es) found"
    if name == "evaluate_return_eligibility":
        return (
            f"Checked 30-day return window: {res['days_since_delivery']} days since delivery -> "
            f"policy decision: {res['decision'].upper()}"
        )
    if name == "create_rma_and_label":
        return f"Generated Return Label {res['rma_id']} ({res['resolution_type']}, ${res['amount']:.2f})"
    if name == "check_return_status":
        if not res.get("found", True):
            return f"Return status lookup: {res.get('error', 'not found')}"
        return f"Checked status for {res['order_id']}: {res['return_status']}"
    if name == "cancel_return_request":
        return f"Cancelled return request for {res['order_id']}"
    return f"Escalated to human ops: ticket {res['ticket_id']} (high priority)"


def policy_and_tool_executor(s: State) -> dict:
    memo, parts, called = s["memo"], [], list(s["called"])
    for c in s["pending"]:
        name, args = c["name"], c["args"]
        res = _guard(name, args, memo) or run_tool(name, args)
        oid = str(args.get("order_id", "")).strip().upper()
        if "error" not in res:
            memo["last_tool_error"] = None
            if name == "lookup_order":
                memo["lookups"].add(res["order_id"])
                memo["last_order"] = res["order_id"]
                memo["last_lookup_error"] = None
                memo.setdefault("orders", {})[res["order_id"]] = res
            elif name == "search_orders":
                memo["last_search"] = res
            elif name == "evaluate_return_eligibility":
                memo["evals"][oid] = res
            elif name == "create_rma_and_label":
                memo["rmas"][oid] = res
            elif name == "escalate_to_human":
                memo["escalated"].add(oid)
                memo["tickets"][oid] = res
            elif name == "check_return_status":
                memo["last_status"] = res
            elif name == "cancel_return_request":
                memo["last_cancel"] = res
                memo["rmas"].pop(oid, None)
                memo["evals"].pop(oid, None)
                memo["escalated"].discard(oid)
                memo["tickets"].pop(oid, None)
        else:
            memo["last_tool_error"] = res["error"]
            if name == "lookup_order":
                memo["last_lookup_error"] = res["error"]
            elif name == "check_return_status":
                memo["last_status"] = res

        called.append(name)
        s["actions"].append(_describe(name, res))
        if ONLINE:
            if c.get("forced"):
                s["contents"].append(
                    types.Content(role="model", parts=[types.Part.from_function_call(name=name, args=args)])
                )
            parts.append(types.Part.from_function_response(name=name, response={"result": res}))
    if ONLINE and parts:
        s["contents"].append(types.Content(role="user", parts=parts))
    return {"pending": [], "called": called, "actions": s["actions"]}


# ---------------- node 3: escalation check + step guardrail ----------------
def human_escalation_check(s: State) -> dict:
    memo = s["memo"]
    for oid, ev in memo["evals"].items():
        if ev["decision"] == "escalate" and oid not in memo["escalated"]:
            return {
                "pending": [
                    {
                        "name": "escalate_to_human",
                        "forced": True,
                        "args": {
                            "order_id": oid,
                            "escalation_reason": "; ".join(ev["reasons"]),
                            "summary": (
                                f"Auto-escalated by policy engine. Days since delivery: {ev['days_since_delivery']}, "
                                f"amount ${ev['price']:.2f}, returns in last 30d: {ev['recent_returns_30d']}."
                            ),
                        },
                    }
                ]
            }
    if s["steps"] >= MAX_STEPS and not s["reply"]:
        oid, upd = memo["last_order"], {"reply": LIMIT_MSG, "pending": []}
        if oid and oid not in memo["escalated"] and oid not in memo["rmas"]:
            upd["pending"] = [
                {
                    "name": "escalate_to_human",
                    "forced": True,
                    "args": {
                        "order_id": oid,
                        "escalation_reason": "Agent step limit reached",
                        "summary": "Automated agent exceeded its tool-loop guardrail.",
                    },
                }
            ]
        return upd
    return {"pending": []}


# ---------------- offline planner (used when GEMINI_API_KEY is unset) ----------------
def _parse_reason(low: str) -> str | None:
    if re.search(r"defect|broken|stopped|not work|faulty|dead|malfunction", low):
        return "defective"
    if re.search(r"damag|crack|smash|broken in|dent|scratch", low):
        return "damaged"
    if re.search(r"wrong item|wrong size|wrong color|wrong product|\bwrong\b", low):
        return "wrong_item"
    if re.search(r"changed|don'?t (like|want)|no longer|mind|fit|too small|too big", low):
        return "changed_mind"
    return None


def _parse_resolution(low: str) -> str | None:
    if re.search(r"store credit|\bcredit\b", low):
        return "store_credit"
    if re.search(r"exchange|replace|replacement|swap", low):
        return "exchange"
    if re.search(r"refund|money back", low):
        return "refund"
    return None


def _offline_reason(s: State) -> dict:
    m, t, called = s["memo"], s["text"], s["called"]
    low = t.lower()

    found_ord = re.search(r"ORD-\d+", t, re.I)
    found_rma = re.search(r"RMA-\d+", t, re.I)
    email = re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", t)

    # 1. Cancel return intent
    if re.search(r"\bcancel\b|\bkeep it\b|never\s?mind", low):
        oid = found_ord.group(0).upper() if found_ord else m.get("last_order")
        if not oid:
            return {"pending": [], "reply": "Which order ID would you like to cancel the return for (e.g. ORD-101)?"}
        if "cancel_return_request" not in called:
            return {"pending": [{"name": "cancel_return_request", "args": {"order_id": oid, "reason": "Customer requested via chat"}}], "reply": ""}
        if m.get("last_tool_error"):
            return {"pending": [], "reply": f"I couldn't cancel that return: {m['last_tool_error']}"}
        c = m.get("last_cancel", {})
        return {"pending": [], "reply": f"Done — your return request for {oid}" + (f" ({c['rma_id']})" if c.get("rma_id") else "") + " has been cancelled."}

    # 2. Check return status intent
    if found_rma or (re.search(r"\bstatus\b|\btrack|\bwhere is my\b", low) and "return" in low or found_rma):
        if "check_return_status" not in called:
            args = {}
            if found_rma:
                args["rma_id"] = found_rma.group(0).upper()
            elif found_ord:
                args["order_id"] = found_ord.group(0).upper()
            elif m.get("last_order"):
                args["order_id"] = m["last_order"]
            if args:
                return {"pending": [{"name": "check_return_status", "args": args}], "reply": ""}
        elif m.get("last_status"):
            st = m["last_status"]
            if not st.get("found", True):
                return {"pending": [], "reply": st.get("error", "Could not find that return.")}
            rma = st.get("rma")
            tkt = st.get("ticket")
            if rma:
                return {
                    "pending": [],
                    "reply": (
                        f"Order {st['order_id']} ({st['item_name']}) currently has RMA {rma['rma_id']} "
                        f"with status **{rma['status']}** ({rma['resolution_type'].replace('_', ' ')} of ${rma['amount']:.2f}). "
                        f"Tracking: {rma['carrier']} `{rma['tracking_number']}` — Label: {rma['label_url']}"
                    ),
                }
            if tkt:
                return {
                    "pending": [],
                    "reply": (
                        f"Order {st['order_id']} ({st['item_name']}) is currently under escalation ticket "
                        f"{tkt['ticket_id']} (status: **{tkt['status']}**, priority: {tkt['priority']}). "
                        f"Reason: {tkt['escalation_reason']}"
                    ),
                }
            return {"pending": [], "reply": f"Order {st['order_id']} ({st['item_name']}) status is: {st['return_status']}."}

    # 3. Resolve Order ID (directly or via search_orders)
    oid = found_ord.group(0).upper() if found_ord else m.get("last_order")
    if not oid:
        if "search_orders" not in called:
            q = email.group(0) if email else ""
            if not q:
                # Look for potential customer name / product words if meaningful
                cleaned = re.sub(r"\b(hi|hello|i|want|to|return|my|order|the|a|an|is|it|for|refund|exchange|please|changed|mind)\b", " ", low).strip()
                if len(cleaned) >= 3:
                    q = cleaned.split()[0]
            if q:
                return {"pending": [{"name": "search_orders", "args": {"query": q}}], "reply": ""}
        sr = m.get("last_search")
        if sr and sr.get("count") == 1:
            oid = sr["orders"][0]["order_id"]
        elif sr and sr.get("count", 0) > 1:
            lines = "\n".join(f"- {o['order_id']}: {o['item_name']} (${o['price']:.2f})" for o in sr["orders"][:5])
            return {"pending": [], "reply": f"I found a few matching orders:\n{lines}\nWhich order ID would you like to work with?"}
        else:
            return {"pending": [], "reply": "I can help with that! Could you share your order ID (e.g. ORD-101) or email address?"}

    # 4. Lookup order if not yet verified in this session
    if oid not in m["lookups"]:
        if "lookup_order" not in called:
            args = {"order_id": oid}
            if email:
                args["customer_email"] = email.group(0)
            return {"pending": [{"name": "lookup_order", "args": args}], "reply": ""}
        return {"pending": [], "reply": f"Sorry, I couldn't verify that: {m.get('last_lookup_error', 'order not found')}"}

    order_info = m.get("orders", {}).get(oid, {})

    # 5. Evaluate eligibility (only once per order unless user supplies new reason/opened details)
    parsed_reason = _parse_reason(low)
    opened = bool(re.search(r"\b(opened|used|unboxed|worn|tried)\b", low)) and "unopened" not in low
    explicit_open_mention = bool(re.search(r"\b(opened|unopened|sealed|used|unboxed|worn|tried)\b", low))

    ev = m["evals"].get(oid)
    if not ev:
        if not parsed_reason and "return" in low and not explicit_open_mention and "evaluate_return_eligibility" not in called:
            return {
                "pending": [],
                "reply": (
                    f"I found order {oid} ({order_info.get('item_name', 'your item')}, ${order_info.get('price', 0):.2f}). "
                    "Could you let me know why you'd like to return it (e.g. defective, damaged, wrong item, or changed mind) "
                    "and whether the package has been opened?"
                ),
            }
        reason = parsed_reason or "other"
        if "evaluate_return_eligibility" not in called:
            return {
                "pending": [
                    {
                        "name": "evaluate_return_eligibility",
                        "args": {"order_id": oid, "reason": reason, "is_opened": opened},
                    }
                ],
                "reply": "",
            }
        return {"pending": [], "reply": "I couldn't evaluate that return. Please try again."}

    # 6. Approved -> choose resolution & create RMA
    if ev["decision"] == "approved" and oid not in m["rmas"]:
        res = _parse_resolution(low)
        if not res:
            # If user is in a follow-up turn without mentioning a resolution, ask cleanly
            opts = ", ".join(r.replace("_", " ") for r in ev["allowed_resolutions"])
            fee_note = (
                f" Note: a {ev['restocking_fee_pct']}% restocking fee applies to opened changed-mind returns."
                if ev.get("restocking_fee_pct")
                else ""
            )
            reason_note = f" {' '.join(ev['reasons'])}" if ev["reasons"] else ""
            return {
                "pending": [],
                "reply": f"Good news — {oid} is eligible for return.{reason_note}{fee_note} Which resolution would you prefer: {opts}?",
            }
        if res not in ev["allowed_resolutions"]:
            fallback = ev["allowed_resolutions"][0]
            if res == "refund" and "refund" not in ev["allowed_resolutions"]:
                # Offer allowed options if cash refund was requested on >30d defect, unless user already knows
                if "exchange" in low or "credit" in low:
                    res = fallback
                else:
                    opts = " or ".join(r.replace("_", " ") for r in ev["allowed_resolutions"])
                    return {
                        "pending": [],
                        "reply": f"{' '.join(ev['reasons'])} Would you like an {opts} instead?",
                    }
            else:
                res = fallback

        if "create_rma_and_label" not in called:
            return {
                "pending": [
                    {
                        "name": "create_rma_and_label",
                        "args": {"order_id": oid, "resolution_type": res, "reason": ev.get("reason", "other")},
                    }
                ],
                "reply": "",
            }

    if oid in m["rmas"]:
        r = m["rmas"][oid]
        fee = (
            f" A {ev['restocking_fee_pct']}% restocking fee (${r['restocking_fee']:.2f}) was applied because the item was opened."
            if r["restocking_fee"]
            else ""
        )
        note = f" {' '.join(ev['reasons'])}" if ev["reasons"] else ""
        return {
            "pending": [],
            "reply": (
                f"Your return is approved! **{r['rma_id']}**: {r['resolution_type'].replace('_', ' ')} of "
                f"**${r['amount']:.2f}**.{fee}{note} Tracking: `{r['tracking_number']}` — "
                f"Printable label: {r['label_url']}"
            ),
        }

    if ev["decision"] == "escalate":
        tk = m["tickets"].get(oid, {}).get("ticket_id", "pending")
        return {
            "pending": [],
            "reply": (
                f"Thanks for your patience. This return requires a specialist's review ({' '.join(ev['reasons'])}). "
                f"I've opened high-priority ticket **{tk}**; our team will follow up shortly."
            ),
        }

    return {"pending": [], "reply": f"I'm sorry, I can't approve this return. {' '.join(ev['reasons'])}"}


# ---------------- graph ----------------
def _build():
    g = StateGraph(State)
    g.add_node("agent_reason", agent_reason)
    g.add_node("policy_and_tool_executor", policy_and_tool_executor)
    g.add_node("human_escalation_check", human_escalation_check)
    g.add_edge(START, "agent_reason")
    g.add_conditional_edges(
        "agent_reason",
        lambda s: "exec" if s["pending"] else "end",
        {"exec": "policy_and_tool_executor", "end": END},
    )
    g.add_edge("policy_and_tool_executor", "human_escalation_check")
    g.add_conditional_edges(
        "human_escalation_check",
        lambda s: "exec" if s["pending"] else ("end" if s["reply"] else "reason"),
        {"exec": "policy_and_tool_executor", "end": END, "reason": "agent_reason"},
    )
    return g.compile()


GRAPH = _build()
SESSIONS: dict = {}


def reset_sessions():
    SESSIONS.clear()


def _save_chat_turn(session_id: str, user_msg: str, reply: str, actions: list, photo_data_url: str | None):
    with SessionLocal() as db:
        sess = db.get(ChatSession, session_id)
        if not sess:
            title = user_msg.strip()[:48] + ("..." if len(user_msg.strip()) > 48 else "")
            sess = ChatSession(session_id=session_id, title=title or "Return Inquiry")
            db.add(sess)
        else:
            sess.updated_at = now()
        db.add(
            ChatMessage(
                session_id=session_id,
                role="user",
                content=user_msg,
                actions_json="[]",
                photo_data_url=photo_data_url,
            )
        )
        db.add(
            ChatMessage(
                session_id=session_id,
                role="bot",
                content=reply,
                actions_json=json.dumps(actions),
            )
        )
        db.commit()


def run_turn(session_id: str, message: str, image_b64: str | None = None, image_mime: str | None = None) -> dict:
    sess = SESSIONS.setdefault(session_id, {"contents": [], "memo": _new_memo(), "last_photo": None})
    photo_data_url = f"data:{image_mime or 'image/jpeg'};base64,{image_b64}" if image_b64 else None
    if photo_data_url:
        sess["last_photo"] = photo_data_url

    if ONLINE:
        parts = [types.Part.from_text(text=message)]
        if image_b64:
            parts.append(types.Part.from_bytes(data=base64.b64decode(image_b64), mime_type=image_mime or "image/jpeg"))
        sess["contents"].append(types.Content(role="user", parts=parts))

    text = message + (" [photo attached]" if image_b64 else "")
    active_photo = photo_data_url or sess.get("last_photo")
    token = set_turn_photo(active_photo)
    try:
        out = GRAPH.invoke(
            {
                "contents": sess["contents"],
                "pending": [],
                "memo": sess["memo"],
                "steps": 0,
                "actions": [],
                "reply": "",
                "called": [],
                "text": text,
            },
            {"recursion_limit": 60},
        )
    finally:
        reset_turn_photo(token)

    if sess["memo"].get("rmas") or sess["memo"].get("escalated"):
        sess["last_photo"] = None

    reply = out["reply"] or "(no response)"
    actions = out["actions"]
    _save_chat_turn(session_id, message, reply, actions, photo_data_url)
    return {
        "reply": reply,
        "actions": actions,
        "mode": "gemini" if ONLINE else "offline-demo",
        "model": MODEL,
    }
