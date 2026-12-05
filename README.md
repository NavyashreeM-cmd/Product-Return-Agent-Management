# ReturnFlow AI — Agentic Return & Refund Management

Full-stack agentic product return, RMA lifecycle, and escalation management platform built with **FastAPI**, **LangGraph**, **Google Gemini (`google-genai`)**, **SQLite / SQLAlchemy**, and a modern Operations Console UI.

All return policy rules are enforced deterministically in Python (`backend/tools.py`) rather than relying solely on prompt instructions.

## Key Features

- **Dual-Mode Agentic Workflow (LangGraph)**:
  - **Gemini AI Mode**: Multi-turn reasoning, tool calling, and multimodal defect photo inspection using `google-genai`.
  - **Offline Rule Engine Mode**: Works out of the box without an API key using the exact same LangGraph nodes, tools, and policy guards.
  - **In-UI Gemini API Configuration**: Click the top-right status pill anytime to validate, connect, or switch models without editing code.
- **Deterministic Return Policy Guards**:
  - **30-Day Standard Window**: Full refund, exchange, or store credit within 30 days of delivery.
  - **90-Day Defect Coverage**: Defective items accepted up to 90 days (days 31–90: exchange or store credit only).
  - **10% Restocking Fee**: Automatically applied when an opened item is returned for `changed_mind`.
  - **Non-Returnable Categories**: `final_sale` and `perishable` items are blocked.
  - **Automatic Human Escalation**: Orders > `$500` or customers with `>= 3` non-cancelled returns in 30 days automatically open a high-priority ticket.
- **Complete Return Lifecycle & Operations Console**:
  - Persistent SQLite storage for Orders, RMAs, Escalation Tickets, Policy Evaluations, Chat Sessions, and immutable Audit Events (`ReturnEvent`).
  - **RMA Lifecycle Tracking**: `Label Issued` → `In Transit` → `Received` → `Inspected` → `Completed` (or `Cancelled`).
  - **Printable Shipping Labels**: Dynamic `/api/rmas/{rma_id}/label` HTML/SVG barcode labels ready to print.
  - **Escalation Queue**: Ops specialists can mark tickets `In Review`, `Approve & Issue RMA`, or `Reject`.
  - **Order Inspector Drawer, Search/Filters, Custom Order Creation, & CSV Exports**.

## Quick Start

```bash
# 1. Create and activate virtual environment
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS/Linux:
# source .venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Configure environment (optional - works in offline demo mode without a key)
cp .env.example .env
# Edit .env and set GEMINI_API_KEY=your_key_here (or configure it directly in the web UI)

# 4. Run the application
uvicorn backend.main:app --reload --port 8000
```

Open **http://localhost:8000** in your browser.

## Running Tests

```bash
pytest -v
```

## Project Structure

```
return-agent/
├── backend/
│   ├── agent.py        # LangGraph workflow, Gemini client & runtime config, offline planner
│   ├── database.py     # SQLAlchemy engine & session setup
│   ├── main.py         # FastAPI endpoints, printable labels, CSV exports, static UI mount
│   ├── models.py       # SQLAlchemy ORM models & Pydantic v2 validation schemas
│   ├── seed.py         # Demo dataset (ORD-098 through ORD-110 + initial RMAs/events)
│   └── tools.py        # Deterministic policy engine & agent tool implementations
├── frontend/
│   ├── index.html      # ReturnFlow AI workspace, inspector drawer, settings & order modals
│   ├── styles.css      # Responsive dark operations theme
│   └── app.js          # Multi-session chat, live KPIs, RMA lifecycle & escalation controls
├── tests/
│   └── test_returns.py # End-to-end policy, multi-turn chat, lifecycle, and API tests
├── .env.example
├── .gitignore
└── requirements.txt
```

## Pushing to Git

`.gitignore` excludes `.env`, `.venv/`, `__pycache__/`, and `returns.db` so secrets and local databases are never committed.

```bash
git remote add origin <your-repo-url>
git branch -M main
git push -u origin main
```
