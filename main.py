"""
Rooh Gastronomy — Order Management System
------------------------------------------
Endpoints:
  POST /woocommerce/webhook       ← WooCommerce sends orders here
  POST /telegram/webhook          ← Telegram webhook (production)
  POST /orders                    ← Telegram bot / manual orders
  GET  /orders                    ← List orders (dashboard)
  PATCH /orders/{ref}/status      ← Update status → notifies customer
  POST /menu/upload               ← Upload menu PDF/TXT for RAG
  GET  /dashboard/ui              ← Live orders + stats dashboard
  GET  /health                    ← Render health check

Run: uvicorn main:app --host 0.0.0.0 --port 8002
"""

import os, json, hmac, hashlib, re, base64, asyncio
from datetime import datetime, timedelta
from typing import Optional, List
from fastapi import FastAPI, Depends, HTTPException, Request, UploadFile, File, Form, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.orm import Session
from pydantic import BaseModel
from openai import OpenAI
from dotenv import load_dotenv
import random, string

from models import create_tables, get_db, Order, TelegramSession, MenuDoc, QueryLog
from rag import retrieve_menu_context, ingest_menu_text

load_dotenv()

app = FastAPI(title="Rooh Gastronomy — Orders", version="2.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

llm = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
BOT_TOKEN   = os.getenv("TELEGRAM_BOT_TOKEN", "")
WOO_SECRET  = os.getenv("WOOCOMMERCE_WEBHOOK_SECRET", "")
REST_NAME   = os.getenv("RESTAURANT_NAME", "Rooh Gastronomy")

# Telegram bot application (lazy init)
_tg_app = None

# ── Startup ───────────────────────────────────────────────────────────────────

@app.on_event("startup")
async def startup():
    create_tables()
    # Init RAG with fallback menu
    try:
        from rag import get_collection
        get_collection()
        print("[RAG] Menu knowledge base ready")
    except Exception as e:
        print(f"[RAG] Warning: {e}")
    # Set up Telegram webhook or polling
    await _init_telegram()

async def _init_telegram():
    global _tg_app
    if not BOT_TOKEN:
        print("[Telegram] No BOT_TOKEN set — bot disabled")
        return
    from telegram_bot import build_app
    _tg_app = build_app()
    webhook_url = os.getenv("TELEGRAM_WEBHOOK_URL", "")
    if webhook_url:
        # Production: register webhook with Telegram
        try:
            from telegram import Bot
            bot = Bot(token=BOT_TOKEN)
            await bot.set_webhook(
                url=f"{webhook_url}/telegram/webhook",
                allowed_updates=["message", "callback_query"]
            )
            print(f"[Telegram] Webhook set: {webhook_url}/telegram/webhook")
        except Exception as e:
            print(f"[Telegram] Webhook setup failed: {e}")
    else:
        # Dev: run polling in background thread
        import threading
        def run():
            from telegram_bot import run_polling
            run_polling()
        t = threading.Thread(target=run, daemon=True)
        t.start()
        print("[Telegram] Polling mode started")

# ── Helpers ───────────────────────────────────────────────────────────────────

def _gen_ref() -> str:
    suffix = "".join(random.choices(string.ascii_uppercase + string.digits, k=5))
    return f"ORD-{datetime.utcnow().strftime('%Y%m%d')}-{suffix}"

def _prep_minutes(items: list, order_type: str) -> int:
    base = 15 if order_type == "takeaway" else 20
    return min(base + len(items) * 2, 45)

async def _notify_customer(chat_id: str, order_ref: str, status: str):
    if not chat_id or not BOT_TOKEN:
        return
    from telegram_bot import send_order_update
    await send_order_update(BOT_TOKEN, chat_id, order_ref, status)

async def _notify_staff_channel(order: Order):
    """Post new order summary to a staff Telegram channel if STAFF_CHANNEL_ID is set."""
    channel_id = os.getenv("STAFF_TELEGRAM_CHANNEL_ID", "")
    if not channel_id or not BOT_TOKEN:
        return
    try:
        items = json.loads(order.items) if isinstance(order.items, str) else order.items
        item_lines = "\n".join(f"  • {i['name']} ×{i.get('qty',1)}" for i in items)
        source_emoji = {"woocommerce":"🌐","telegram":"📱","phone":"📞","walkin":"🚶"}.get(order.source,"📋")
        msg = (
            f"🆕 *New Order!* {source_emoji} {order.source.upper()}\n"
            f"Ref: `{order.order_ref}`\n"
            f"Type: {order.order_type.upper()}\n"
            f"Customer: {order.customer_name}\n"
            f"Items:\n{item_lines}\n"
            f"💶 Total: €{order.total_amount:.2f}\n"
            f"Priority: {order.ai_priority or 'normal'}"
        )
        from telegram import Bot
        bot = Bot(token=BOT_TOKEN)
        await bot.send_message(chat_id=int(channel_id), text=msg, parse_mode="Markdown")
    except Exception as e:
        print(f"[Staff notify] {e}")

def _ai_classify(items_text: str) -> dict:
    """Use LLM to classify order and add kitchen notes."""
    try:
        resp = llm.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role":"user","content":
                f"Restaurant order items: {items_text}\n"
                "Return ONLY JSON:\n"
                '{"priority":"normal","prep_minutes":20,"kitchen_notes":"brief instruction","allergens":[]}'
            }],
            max_tokens=150
        )
        raw = resp.choices[0].message.content.strip().replace("```json","").replace("```","")
        return json.loads(raw)
    except Exception:
        return {"priority":"normal","prep_minutes":20,"kitchen_notes":"Standard prep","allergens":[]}

# ── Pydantic schemas ──────────────────────────────────────────────────────────

class OrderItem(BaseModel):
    name: str
    qty: int = 1
    price: float
    category: Optional[str] = None

class OrderCreate(BaseModel):
    customer_name: str
    customer_phone: Optional[str] = None
    customer_email: Optional[str] = None
    order_type: str                   # delivery | takeaway | dine_in
    items: List[OrderItem]
    delivery_address: Optional[str] = None
    source: str = "api"
    telegram_chat_id: Optional[str] = None
    payment_method: Optional[str] = None

class StatusUpdate(BaseModel):
    status: str

class MenuQuery(BaseModel):
    question: str

# ── ORDERS ────────────────────────────────────────────────────────────────────

@app.post("/orders", summary="Place a new order")
async def create_order(order: OrderCreate, background: BackgroundTasks, db: Session = Depends(get_db)):
    if order.order_type == "delivery" and not order.delivery_address:
        raise HTTPException(400, "delivery_address required for delivery orders")

    items_list = [i.model_dump() for i in order.items]
    subtotal   = sum(i.price * i.qty for i in order.items)
    delivery_fee = 3.0 if order.order_type == "delivery" else 0.0
    total      = subtotal + delivery_fee
    items_text = ", ".join(f"{i.qty}x {i.name}" for i in order.items)

    # AI classify
    ai = _ai_classify(items_text)
    prep_mins = ai.get("prep_minutes", 20)
    ready_at  = datetime.utcnow() + timedelta(minutes=prep_mins)
    delivery_at = ready_at + timedelta(minutes=20) if order.order_type == "delivery" else None

    ref = _gen_ref()
    db_order = Order(
        order_ref=ref,
        source=order.source,
        customer_name=order.customer_name,
        customer_phone=order.customer_phone,
        customer_email=order.customer_email,
        order_type=order.order_type,
        items=json.dumps(items_list),
        subtotal=subtotal,
        delivery_fee=delivery_fee,
        total_amount=total,
        delivery_address=order.delivery_address,
        status="confirmed",
        kitchen_notes=ai.get("kitchen_notes",""),
        ai_priority=ai.get("priority","normal"),
        allergen_flags=json.dumps(ai.get("allergens",[])),
        payment_method=order.payment_method,
        telegram_chat_id=order.telegram_chat_id,
        estimated_ready=ready_at,
        estimated_delivery=delivery_at,
    )
    db.add(db_order)
    db.commit()
    db.refresh(db_order)

    background.add_task(_notify_staff_channel, db_order)

    return {
        "order_ref": ref,
        "status": "confirmed",
        "subtotal": subtotal,
        "delivery_fee": delivery_fee,
        "total_amount": total,
        "prep_minutes": prep_mins,
        "estimated_ready": ready_at.isoformat(),
        "estimated_delivery": delivery_at.isoformat() if delivery_at else None,
        "kitchen_notes": ai.get("kitchen_notes",""),
        "priority": ai.get("priority","normal"),
        "allergens": ai.get("allergens",[]),
        "items": items_list,
    }


async def create_order_direct(payload: dict) -> dict:
    """
    Called directly by the Telegram bot (same process) — no HTTP needed.
    Accepts the raw dict the bot builds and saves it to the DB.
    This is the key fix: bot → direct function call → DB, not bot → HTTP → API.
    """
    db = next(get_db_direct())
    try:
        items_raw   = payload.get("items", [])
        order_type  = payload.get("order_type", "takeaway")

        # Normalise items — bot sends dicts with 'name','price','qty'
        items_list  = []
        subtotal    = 0.0
        items_text  = []
        for i in items_raw:
            name  = i.get("name", "Unknown")
            price = float(i.get("price", 0))
            qty   = int(i.get("qty", 1))
            items_list.append({"name": name, "price": price, "qty": qty,
                                "category": i.get("category","")})
            subtotal    += price * qty
            items_text.append(f"{qty}x {name}")

        delivery_fee = 3.0 if order_type == "delivery" else 0.0
        total        = round(subtotal + delivery_fee, 2)

        ai        = _ai_classify(", ".join(items_text))
        prep_mins = ai.get("prep_minutes", 20)
        ready_at  = datetime.utcnow() + timedelta(minutes=prep_mins)
        delivery_at = ready_at + timedelta(minutes=20) if order_type == "delivery" else None

        ref = _gen_ref()
        db_order = Order(
            order_ref        = ref,
            source           = payload.get("source", "telegram"),
            customer_name    = payload.get("customer_name", "Customer"),
            customer_phone   = payload.get("customer_phone", ""),
            customer_email   = payload.get("customer_email", ""),
            order_type       = order_type,
            items            = json.dumps(items_list),
            subtotal         = subtotal,
            delivery_fee     = delivery_fee,
            total_amount     = total,
            delivery_address = payload.get("delivery_address", ""),
            status           = "confirmed",
            kitchen_notes    = ai.get("kitchen_notes", ""),
            ai_priority      = ai.get("priority", "normal"),
            allergen_flags   = json.dumps(ai.get("allergens", [])),
            telegram_chat_id = payload.get("telegram_chat_id", ""),
            estimated_ready  = ready_at,
            estimated_delivery = delivery_at,
        )
        db.add(db_order)
        db.commit()
        db.refresh(db_order)

        # Notify staff channel
        asyncio.create_task(_notify_staff_channel(db_order))

        return {
            "order_ref":         ref,
            "status":            "confirmed",
            "subtotal":          subtotal,
            "delivery_fee":      delivery_fee,
            "total_amount":      total,
            "prep_minutes":      prep_mins,
            "requested_slot":    payload.get("requested_slot", ""),
            "estimated_ready":   ready_at.isoformat(),
            "estimated_delivery": delivery_at.isoformat() if delivery_at else None,
            "kitchen_notes":     ai.get("kitchen_notes", ""),
            "priority":          ai.get("priority", "normal"),
            "allergens":         ai.get("allergens", []),
            "items":             items_list,
            "order_type":        order_type,
        }
    except Exception as e:
        raise RuntimeError(f"create_order_direct failed: {e}") from e
    finally:
        db.close()


def get_db_direct():
    """DB session generator for direct (non-FastAPI) calls."""
    from models import SessionLocal
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@app.get("/orders", summary="List orders")
def list_orders(
    status: Optional[str] = None,
    source: Optional[str] = None,
    limit: int = 100,
    db: Session = Depends(get_db)
):
    q = db.query(Order).order_by(Order.created_at.desc())
    if status:
        q = q.filter(Order.status == status)
    if source:
        q = q.filter(Order.source == source)
    return [_order_dict(o) for o in q.limit(limit).all()]


@app.get("/orders/{order_ref}", summary="Get single order")
def get_order(order_ref: str, db: Session = Depends(get_db)):
    o = db.query(Order).filter(Order.order_ref == order_ref).first()
    if not o:
        raise HTTPException(404, "Order not found")
    return _order_dict(o)


@app.patch("/orders/{order_ref}/status", summary="Update order status")
async def update_status(order_ref: str, update: StatusUpdate, background: BackgroundTasks, db: Session = Depends(get_db)):
    o = db.query(Order).filter(Order.order_ref == order_ref).first()
    if not o:
        raise HTTPException(404, "Order not found")
    valid = ["received","confirmed","preparing","ready","out_for_delivery","delivered","cancelled"]
    if update.status not in valid:
        raise HTTPException(400, f"Invalid status. Use: {valid}")
    o.status = update.status
    o.updated_at = datetime.utcnow()
    db.commit()
    if o.telegram_chat_id:
        background.add_task(_notify_customer, o.telegram_chat_id, order_ref, update.status)
    return {"order_ref": order_ref, "status": update.status}


@app.get("/analytics", summary="Order analytics")
def analytics(db: Session = Depends(get_db)):
    all_orders = db.query(Order).all()
    today = datetime.utcnow().date()
    today_orders = [o for o in all_orders if o.created_at.date() == today]
    by_source = {}
    for o in all_orders:
        by_source[o.source] = by_source.get(o.source, 0) + 1
    by_status = {}
    for o in all_orders:
        by_status[o.status] = by_status.get(o.status, 0) + 1
    return {
        "today": {
            "total": len(today_orders),
            "revenue": round(sum(o.total_amount for o in today_orders), 2),
            "delivery": len([o for o in today_orders if o.order_type=="delivery"]),
            "takeaway": len([o for o in today_orders if o.order_type=="takeaway"]),
            "dine_in":  len([o for o in today_orders if o.order_type=="dine_in"]),
            "pending":  len([o for o in today_orders if o.status not in ["delivered","cancelled"]]),
        },
        "all_time": {
            "total": len(all_orders),
            "revenue": round(sum(o.total_amount for o in all_orders), 2),
            "by_source": by_source,
            "by_status": by_status,
        }
    }

# ── WOOCOMMERCE WEBHOOK ───────────────────────────────────────────────────────

@app.post("/woocommerce/webhook", summary="WooCommerce order webhook")
async def woo_webhook(request: Request, background: BackgroundTasks, db: Session = Depends(get_db)):
    """
    WooCommerce → Settings → Advanced → Webhooks
    Topic:  order.created
    URL:    https://your-app.onrender.com/woocommerce/webhook
    Secret: set in .env as WOOCOMMERCE_WEBHOOK_SECRET
    """
    body = await request.body()

    # Verify HMAC signature
    if WOO_SECRET:
        sig = request.headers.get("X-WC-Webhook-Signature","")
        mac = base64.b64encode(
            hmac.new(WOO_SECRET.encode(), body, hashlib.sha256).digest()
        ).decode()
        if not hmac.compare_digest(sig, mac):
            raise HTTPException(401, "Invalid webhook signature")

    try:
        data = json.loads(body)
    except Exception:
        raise HTTPException(400, "Invalid JSON")

    # Parse WooCommerce order
    woo_id    = str(data.get("id",""))
    status_map = {
        "pending":"received","processing":"confirmed","on-hold":"received",
        "completed":"delivered","cancelled":"cancelled","refunded":"cancelled"
    }
    woo_status = data.get("status","processing")
    our_status = status_map.get(woo_status, "confirmed")

    # Check duplicate
    if db.query(Order).filter(Order.woo_order_id == woo_id).first():
        return {"message": "duplicate, ignored"}

    billing  = data.get("billing", {})
    shipping = data.get("shipping", {})

    # Build address
    addr_parts = [
        shipping.get("address_1") or billing.get("address_1",""),
        shipping.get("address_2") or billing.get("address_2",""),
        shipping.get("city") or billing.get("city",""),
        shipping.get("postcode") or billing.get("postcode",""),
        shipping.get("country") or billing.get("country","DE"),
    ]
    full_address = ", ".join(p for p in addr_parts if p)

    # Map line items
    line_items = data.get("line_items", [])
    items_list = []
    for li in line_items:
        items_list.append({
            "name": li.get("name","Unknown"),
            "qty":  li.get("quantity", 1),
            "price": float(li.get("price", 0)),
            "category": "woocommerce"
        })

    total    = float(data.get("total", 0))
    subtotal = float(data.get("subtotal", total))
    ship_fee = float(data.get("shipping_total", 0))

    order_type = "delivery" if full_address.strip() else "takeaway"
    items_text = ", ".join(f"{i['qty']}x {i['name']}" for i in items_list)
    ai = _ai_classify(items_text)

    ref = _gen_ref()
    ready_at = datetime.utcnow() + timedelta(minutes=ai.get("prep_minutes",25))

    db_order = Order(
        order_ref=ref,
        woo_order_id=woo_id,
        source="woocommerce",
        customer_name=f"{billing.get('first_name','')} {billing.get('last_name','')}".strip() or "Online Customer",
        customer_phone=billing.get("phone",""),
        customer_email=billing.get("email",""),
        order_type=order_type,
        items=json.dumps(items_list),
        subtotal=subtotal,
        delivery_fee=ship_fee,
        total_amount=total,
        delivery_address=full_address,
        status=our_status,
        kitchen_notes=ai.get("kitchen_notes",""),
        ai_priority=ai.get("priority","normal"),
        allergen_flags=json.dumps(ai.get("allergens",[])),
        payment_method=data.get("payment_method_title",""),
        payment_status=data.get("payment_method",""),
        estimated_ready=ready_at,
    )
    db.add(db_order)
    db.commit()
    db.refresh(db_order)

    background.add_task(_notify_staff_channel, db_order)

    return {"received": True, "order_ref": ref, "woo_id": woo_id}


# ── TELEGRAM WEBHOOK (production) ─────────────────────────────────────────────

@app.post("/telegram/webhook", summary="Telegram webhook endpoint")
async def telegram_webhook(request: Request):
    if not _tg_app:
        return {"ok": False, "error": "Bot not initialized"}
    try:
        from telegram import Update
        data = await request.json()
        update = Update.de_json(data, _tg_app.bot)
        await _tg_app.process_update(update)
        return {"ok": True}
    except Exception as e:
        print(f"[Telegram webhook] Error: {e}")
        return {"ok": False, "error": str(e)}


# ── MENU UPLOAD (RAG) ─────────────────────────────────────────────────────────

@app.post("/menu/upload", summary="Upload menu PDF or TXT for AI RAG")
async def upload_menu(
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    """
    Upload your menu as a .txt, .pdf, or image.
    Text is extracted and embedded into ChromaDB vector store.
    The Telegram bot will use this to answer menu questions.
    """
    content = await file.read()
    filename = file.filename or "menu"
    text = ""

    if filename.endswith(".txt"):
        text = content.decode("utf-8", errors="ignore")

    elif filename.endswith(".pdf"):
        # Try to extract text from PDF using GPT-4o vision
        b64 = base64.b64encode(content).decode()
        try:
            resp = llm.chat.completions.create(
                model="gpt-4o",
                messages=[{"role":"user","content":[
                    {"type":"text","text":"Extract ALL text from this menu PDF. Preserve structure, dish names, descriptions, and prices exactly."},
                    {"type":"image_url","image_url":{"url":f"data:application/pdf;base64,{b64}","detail":"high"}}
                ]}],
                max_tokens=3000
            )
            text = resp.choices[0].message.content
        except Exception as e:
            return {"error": f"PDF extraction failed: {e}"}

    elif filename.lower().endswith((".jpg",".jpeg",".png",".webp")):
        b64 = base64.b64encode(content).decode()
        mime = "image/jpeg" if filename.endswith(".jpg") or filename.endswith(".jpeg") else "image/png"
        try:
            resp = llm.chat.completions.create(
                model="gpt-4o",
                messages=[{"role":"user","content":[
                    {"type":"text","text":"Extract ALL menu items, descriptions, and prices from this menu image. Format clearly."},
                    {"type":"image_url","image_url":{"url":f"data:{mime};base64,{b64}","detail":"high"}}
                ]}],
                max_tokens=3000
            )
            text = resp.choices[0].message.content
        except Exception as e:
            return {"error": f"Image extraction failed: {e}"}
    else:
        return {"error": "Supported formats: .txt, .pdf, .jpg, .png"}

    if not text.strip():
        return {"error": "No text could be extracted"}

    # Save to DB
    doc_id = f"menu_{filename.replace('.','_')}_{int(datetime.utcnow().timestamp())}"
    db_doc = MenuDoc(filename=filename, content=text, ingested=False)
    db.add(db_doc)
    db.commit()

    # Ingest into ChromaDB
    chunks = ingest_menu_text(doc_id, text)
    db_doc.ingested = True
    db.commit()

    return {
        "message": f"Menu '{filename}' uploaded and indexed",
        "doc_id": doc_id,
        "chunks_indexed": chunks,
        "characters": len(text),
        "preview": text[:300] + "..."
    }


@app.post("/menu/query", summary="Ask AI about the menu (RAG)")
def menu_query(q: MenuQuery, db: Session = Depends(get_db)):
    context = retrieve_menu_context(q.question)
    resp = llm.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {"role":"system","content":
             f"You are the menu assistant for {REST_NAME}. Answer questions about dishes, ingredients, prices, allergens.\n\nMenu:\n{context}"},
            {"role":"user","content":q.question}
        ],
        max_tokens=300
    )
    answer = resp.choices[0].message.content
    db.add(QueryLog(question=q.question, answer=answer))
    db.commit()
    return {"question":q.question,"answer":answer,"context_used":context[:200]}


# ── DASHBOARD UI ─────────────────────────────────────────────────────────────

@app.get("/dashboard/ui", response_class=HTMLResponse, summary="Live orders dashboard")
def dashboard_ui():
    return HTMLResponse(content=_build_dashboard_html())

def _build_dashboard_html():
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Rooh — Order Dashboard</title>
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@300;400;500;600&family=DM+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
*{box-sizing:border-box;margin:0;padding:0}
:root{
  --ink:#0f1117;--ink2:#3a3d4a;--ink3:#6b6f7e;--ink4:#9ca0b0;
  --surface:#fff;--surface2:#f4f5f8;--surface3:#eceef3;
  --red:#d63b3b;--red-bg:#fff0f0;--red-bd:#f5c0c0;
  --amber:#c47c00;--amber-bg:#fffbec;--amber-bd:#f5d87a;
  --green:#1a7a4a;--green-bg:#edfaf3;--green-bd:#94d9b4;
  --blue:#1860cc;--blue-bg:#eef4ff;--blue-bd:#a8c4f5;
  --purple:#6d28d9;--purple-bg:#f5f3ff;--purple-bd:#c4b5fd;
  --border:#e2e4ec;--radius:10px;--radius-lg:14px;
}
body{font-family:'DM Sans',sans-serif;background:var(--surface2);color:var(--ink);font-size:13px;line-height:1.5}
.shell{display:grid;grid-template-columns:190px 1fr;min-height:100vh}
.nav{background:var(--ink);display:flex;flex-direction:column;position:sticky;top:0;height:100vh;overflow-y:auto}
.nav-logo{padding:18px 16px 14px;border-bottom:1px solid rgba(255,255,255,.07)}
.nav-brand{color:#fff;font-size:14px;font-weight:600;letter-spacing:-.2px}
.nav-sub{color:rgba(255,255,255,.3);font-size:10.5px;margin-top:2px}
.nav-s{padding:12px 10px 4px;color:rgba(255,255,255,.3);font-size:10px;font-weight:500;letter-spacing:.8px;text-transform:uppercase}
.nav-item{display:flex;align-items:center;gap:8px;padding:7px 10px;border-radius:7px;margin:1px 6px;color:rgba(255,255,255,.5);font-size:12px;cursor:pointer;transition:all .15s;text-decoration:none}
.nav-item:hover,.nav-item.active{background:rgba(255,255,255,.08);color:#fff}
.ndot{width:6px;height:6px;border-radius:50%;flex-shrink:0}
.nd-r{background:#f27474}.nd-a{background:#f5c842}.nd-g{background:#5cd68e}.nd-b{background:#70a4f5}.nd-p{background:#c4b5fd}
.nbadge{margin-left:auto;background:rgba(255,255,255,.1);color:rgba(255,255,255,.6);font-size:10px;padding:1px 6px;border-radius:8px}
.nav-footer{margin-top:auto;padding:12px 10px;border-top:1px solid rgba(255,255,255,.07)}
.avatar{width:26px;height:26px;border-radius:50%;background:linear-gradient(135deg,#5b8af5,#9b5cf5);display:flex;align-items:center;justify-content:center;color:#fff;font-size:10px;font-weight:600;flex-shrink:0}
.nuser{display:flex;align-items:center;gap:8px}
.nuname{color:rgba(255,255,255,.6);font-size:11.5px}
.nurole{color:rgba(255,255,255,.3);font-size:10px}
.main{padding:22px;overflow:auto;max-width:1400px}
.topbar{display:flex;align-items:center;justify-content:space-between;margin-bottom:20px;flex-wrap:wrap;gap:10px}
.page-title{font-size:19px;font-weight:600;letter-spacing:-.3px}
.page-sub{color:var(--ink3);font-size:12px;margin-top:1px}
.topbar-right{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.btn{display:inline-flex;align-items:center;gap:5px;padding:6px 13px;border-radius:7px;font-size:12px;font-weight:500;cursor:pointer;border:none;font-family:inherit;transition:all .15s;text-decoration:none;white-space:nowrap}
.btn-ghost{background:var(--surface);border:1px solid var(--border);color:var(--ink2)}
.btn-ghost:hover{background:var(--surface3)}
.btn-primary{background:var(--ink);color:#fff}
.btn-primary:hover{opacity:.85}
.btn-sm{padding:4px 10px;font-size:11.5px}
.tmbadge{background:var(--surface);border:1px solid var(--border);border-radius:7px;padding:5px 11px;font-size:11.5px;color:var(--ink3);font-family:'DM Mono',monospace}
.sdot{width:7px;height:7px;border-radius:50%;background:var(--green);display:inline-block;animation:pulse 2s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.3}}
.kpis{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin-bottom:18px}
.kpi{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius-lg);padding:14px 16px;position:relative;overflow:hidden;cursor:pointer;transition:all .15s}
.kpi:hover{border-color:var(--ink4);transform:translateY(-1px)}
.kpi-acc{position:absolute;top:0;left:0;right:0;height:3px}
.kpi-lbl{font-size:11px;color:var(--ink3);font-weight:500;margin-bottom:6px}
.kpi-val{font-size:26px;font-weight:600;letter-spacing:-.6px;line-height:1}
.kpi-sub{font-size:10.5px;color:var(--ink4);margin-top:5px}
.kv-green{color:var(--green)}.kv-red{color:var(--red)}.kv-amber{color:var(--amber)}.kv-blue{color:var(--blue)}.kv-purple{color:var(--purple)}
.grid-main{display:grid;grid-template-columns:1fr 340px;gap:14px;margin-bottom:14px}
.card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius-lg);overflow:hidden}
.ch{padding:12px 16px;border-bottom:1px solid var(--border);display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}
.ctitle{font-size:12.5px;font-weight:600;color:var(--ink)}
.chint{font-size:11.5px;color:var(--ink4)}
.tbl-wrap{overflow-x:auto}
table.dt{width:100%;border-collapse:collapse}
table.dt th{font-size:10px;font-weight:500;color:var(--ink4);text-transform:uppercase;letter-spacing:.5px;padding:8px 14px;text-align:left;background:var(--surface2);border-bottom:1px solid var(--border);white-space:nowrap}
table.dt td{padding:10px 14px;border-bottom:1px solid var(--surface2);vertical-align:middle;color:var(--ink2);font-size:12px}
table.dt tr:last-child td{border-bottom:none}
table.dt tr:hover td{background:var(--surface2)}
.iname{font-weight:500;color:var(--ink);font-size:12.5px}
.isub{font-size:10.5px;color:var(--ink4);margin-top:1px}
.badge{display:inline-flex;align-items:center;font-size:10.5px;font-weight:500;padding:2px 8px;border-radius:8px;white-space:nowrap}
.b-woo{background:var(--purple-bg);color:var(--purple);border:1px solid var(--purple-bd)}
.b-tg{background:var(--blue-bg);color:var(--blue);border:1px solid var(--blue-bd)}
.b-phone{background:var(--amber-bg);color:var(--amber);border:1px solid var(--amber-bd)}
.b-walkin{background:var(--green-bg);color:var(--green);border:1px solid var(--green-bd)}
.b-api{background:var(--surface3);color:var(--ink3);border:1px solid var(--border)}
.bs-received{background:#f0f0ff;color:#4444aa;border:1px solid #c0c0f0}
.bs-confirmed{background:var(--blue-bg);color:var(--blue);border:1px solid var(--blue-bd)}
.bs-preparing{background:var(--amber-bg);color:var(--amber);border:1px solid var(--amber-bd)}
.bs-ready{background:var(--green-bg);color:var(--green);border:1px solid var(--green-bd)}
.bs-out_for_delivery{background:#fff4e6;color:#b86000;border:1px solid #f0cc80}
.bs-delivered{background:var(--surface3);color:var(--ink3);border:1px solid var(--border)}
.bs-cancelled{background:var(--red-bg);color:var(--red);border:1px solid var(--red-bd)}
.mv{font-family:'DM Mono',monospace;font-size:11.5px;color:var(--ink2)}
.sel{padding:4px 8px;border:1px solid var(--border);border-radius:6px;font-size:11.5px;font-family:inherit;background:var(--surface);color:var(--ink);outline:none;cursor:pointer}
.alert-list{padding:2px 0}
.al-row{display:flex;align-items:flex-start;gap:10px;padding:9px 14px;border-bottom:1px solid var(--surface2);cursor:pointer;transition:background .15s}
.al-row:hover{background:var(--surface2)}
.al-row:last-child{border-bottom:none}
.al-icon{width:26px;height:26px;border-radius:6px;display:flex;align-items:center;justify-content:center;font-size:12px;flex-shrink:0}
.ai-woo{background:var(--purple-bg)}.ai-tg{background:var(--blue-bg)}.ai-urgent{background:var(--red-bg)}
.al-text{font-size:12px;color:var(--ink2);line-height:1.4}
.al-text b{font-weight:600;color:var(--ink)}
.al-meta{font-size:10px;color:var(--ink4);margin-top:1px}
.src-bar{display:flex;gap:6px;padding:12px 16px;flex-wrap:wrap}
.src-chip{display:flex;align-items:center;gap:6px;background:var(--surface2);border:1px solid var(--border);border-radius:7px;padding:7px 11px;font-size:11.5px;color:var(--ink2)}
.src-chip b{font-weight:600;color:var(--ink)}
.scan-row{display:flex;align-items:center;gap:10px;margin:10px 16px;flex-wrap:wrap}
.scan-input{flex:1;min-width:200px;padding:7px 12px;border:1px solid var(--border);border-radius:7px;font-size:12px;font-family:inherit;background:var(--surface2);color:var(--ink);outline:none}
.scan-input:focus{border-color:var(--blue)}
.filter-row{display:flex;gap:6px;padding:0 0 12px;flex-wrap:wrap}
.chip{padding:4px 11px;border-radius:20px;font-size:11.5px;font-weight:500;cursor:pointer;border:1px solid var(--border);background:var(--surface2);color:var(--ink3);transition:all .15s}
.chip.active,.chip:hover{background:var(--ink);color:#fff;border-color:var(--ink)}
.bar-row{display:flex;align-items:center;gap:10px;margin-bottom:8px}
.bar-lbl{font-size:11.5px;color:var(--ink3);width:80px;flex-shrink:0}
.bar-tr{flex:1;height:6px;background:var(--surface3);border-radius:6px;overflow:hidden}
.bar-f{height:100%;border-radius:6px}
.bar-v{font-size:11px;font-family:'DM Mono',monospace;color:var(--ink4);width:30px;text-align:right;flex-shrink:0}
.upload-zone{margin:10px 16px;border:1.5px dashed var(--border);border-radius:var(--radius);padding:16px;text-align:center;cursor:pointer;transition:all .2s}
.upload-zone:hover{border-color:var(--blue);background:var(--blue-bg)}
.upload-zone input{display:none}
.empty{padding:24px;text-align:center;color:var(--ink4);font-size:12px}
.loading{padding:18px;text-align:center;color:var(--ink4);font-size:12px;animation:pulse 1.5s infinite}
.toast{position:fixed;bottom:22px;right:22px;background:var(--ink);color:#fff;padding:9px 16px;border-radius:8px;font-size:12px;z-index:999;transform:translateY(70px);opacity:0;transition:all .3s;pointer-events:none}
.toast.show{transform:translateY(0);opacity:1}
.detail-panel{position:fixed;top:0;right:0;width:400px;height:100vh;background:var(--surface);border-left:1px solid var(--border);z-index:200;overflow-y:auto;transform:translateX(100%);transition:transform .3s;padding:20px}
.detail-panel.open{transform:translateX(0)}
.dp-close{position:absolute;top:14px;right:14px;background:none;border:none;font-size:18px;cursor:pointer;color:var(--ink3)}
@media(max-width:860px){
  .shell{grid-template-columns:1fr}
  .nav{display:none}
  .kpis{grid-template-columns:repeat(2,1fr)}
  .grid-main{grid-template-columns:1fr}
}
</style>
</head>
<body>
<div class="shell">

<!-- Sidebar -->
<nav class="nav">
  <div class="nav-logo">
    <div class="nav-brand">Rooh Gastronomy</div>
    <div class="nav-sub">Order Management</div>
  </div>
  <div class="nav-s">Live</div>
  <a class="nav-item active" href="#"><span class="ndot nd-b"></span>Dashboard</a>
  <a class="nav-item" href="#" onclick="filterSource('woocommerce')"><span class="ndot nd-p"></span>WooCommerce<span class="nbadge" id="nb-woo">0</span></a>
  <a class="nav-item" href="#" onclick="filterSource('telegram')"><span class="ndot nd-b"></span>Telegram Bot<span class="nbadge" id="nb-tg">0</span></a>
  <a class="nav-item" href="#" onclick="filterSource('phone')"><span class="ndot nd-a"></span>Phone Orders</a>
  <a class="nav-item" href="#" onclick="filterSource('walkin')"><span class="ndot nd-g"></span>Walk-in</a>
  <div class="nav-s">Orders</div>
  <a class="nav-item" href="#" onclick="filterStatus('preparing')"><span class="ndot nd-a"></span>In Kitchen<span class="nbadge" id="nb-prep">0</span></a>
  <a class="nav-item" href="#" onclick="filterStatus('ready')"><span class="ndot nd-g"></span>Ready<span class="nbadge" id="nb-ready">0</span></a>
  <a class="nav-item" href="#" onclick="filterStatus('out_for_delivery')"><span class="ndot nd-a"></span>Delivering<span class="nbadge" id="nb-ofd">0</span></a>
  <div class="nav-s">Setup</div>
  <a class="nav-item" href="/docs" target="_blank"><span class="ndot nd-b"></span>API Docs</a>
  <a class="nav-item" href="#" onclick="openMenuUpload()"><span class="ndot nd-g"></span>Upload Menu</a>
  <div class="nav-footer">
    <div class="nuser">
      <div class="avatar">RG</div>
      <div>
        <div class="nuname">Rooh Admin</div>
        <div class="nurole" id="nav-sync">Loading...</div>
      </div>
    </div>
  </div>
</nav>

<!-- Main -->
<main class="main">
  <div class="topbar">
    <div>
      <div class="page-title">Order Dashboard</div>
      <div class="page-sub"><span class="sdot"></span> <span id="last-sync">connecting...</span></div>
    </div>
    <div class="topbar-right">
      <div class="tmbadge" id="clock">--:--</div>
      <button class="btn btn-ghost" onclick="openMenuUpload()">&#8593; Upload Menu</button>
      <button class="btn btn-primary" onclick="openManualOrder()">+ Manual Order</button>
    </div>
  </div>

  <!-- KPIs -->
  <div class="kpis">
    <div class="kpi"><div class="kpi-acc" style="background:var(--blue)"></div><div class="kpi-lbl">Today's Orders</div><div class="kpi-val kv-blue" id="kpi-today">—</div><div class="kpi-sub" id="kpi-today-rev">€0.00 revenue</div></div>
    <div class="kpi" onclick="filterStatus('preparing')"><div class="kpi-acc" style="background:var(--amber)"></div><div class="kpi-lbl">In Kitchen</div><div class="kpi-val kv-amber" id="kpi-prep">—</div><div class="kpi-sub">Preparing now</div></div>
    <div class="kpi" onclick="filterStatus('out_for_delivery')"><div class="kpi-acc" style="background:#b86000)"></div><div class="kpi-lbl">Out for Delivery</div><div class="kpi-val kv-amber" id="kpi-ofd">—</div><div class="kpi-sub">On the road</div></div>
    <div class="kpi" onclick="filterSource('woocommerce')"><div class="kpi-acc" style="background:var(--purple)"></div><div class="kpi-lbl">WooCommerce</div><div class="kpi-val kv-purple" id="kpi-woo">—</div><div class="kpi-sub">Online orders today</div></div>
    <div class="kpi" onclick="filterSource('telegram')"><div class="kpi-acc" style="background:var(--blue)"></div><div class="kpi-lbl">Telegram Bot</div><div class="kpi-val kv-blue" id="kpi-tg">—</div><div class="kpi-sub">Bot orders today</div></div>
  </div>

  <!-- Main grid -->
  <div class="grid-main">
    <!-- Orders table -->
    <div class="card">
      <div class="ch">
        <div class="ctitle">Live Orders</div>
        <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
          <div class="filter-row" id="filter-chips" style="padding:0;margin:0">
            <span class="chip active" onclick="setFilter(this,'all')">All</span>
            <span class="chip" onclick="setFilter(this,'received')">Received</span>
            <span class="chip" onclick="setFilter(this,'confirmed')">Confirmed</span>
            <span class="chip" onclick="setFilter(this,'preparing')">Preparing</span>
            <span class="chip" onclick="setFilter(this,'ready')">Ready</span>
            <span class="chip" onclick="setFilter(this,'out_for_delivery')">Delivering</span>
            <span class="chip" onclick="setFilter(this,'delivered')">Delivered</span>
          </div>
          <select class="sel" id="source-filter" onchange="loadOrders()">
            <option value="">All sources</option>
            <option value="woocommerce">WooCommerce</option>
            <option value="telegram">Telegram</option>
            <option value="phone">Phone</option>
            <option value="walkin">Walk-in</option>
            <option value="api">API</option>
          </select>
        </div>
      </div>
      <div class="tbl-wrap">
        <table class="dt">
          <thead>
            <tr>
              <th>Order</th><th>Source</th><th>Customer</th><th>Type</th>
              <th>Items</th><th>Total</th><th>Status</th><th>Time</th><th>Action</th>
            </tr>
          </thead>
          <tbody id="orders-tbody">
            <tr><td colspan="9" class="loading">Loading orders...</td></tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Right panel -->
    <div style="display:flex;flex-direction:column;gap:14px">

      <!-- New orders feed -->
      <div class="card">
        <div class="ch"><div class="ctitle">Incoming Feed</div><span class="badge b-woo" id="feed-count">0 new</span></div>
        <div class="alert-list" id="order-feed">
          <div class="loading">Watching for orders...</div>
        </div>
      </div>

      <!-- Source breakdown -->
      <div class="card">
        <div class="ch"><div class="ctitle">Orders by Source</div><div class="chint" id="src-total">—</div></div>
        <div style="padding:14px 16px 10px" id="src-bars">
          <div class="loading">Loading...</div>
        </div>
      </div>

      <!-- Menu upload -->
      <div class="card">
        <div class="ch"><div class="ctitle">Menu RAG</div><div class="chint">AI-powered menu Q&A</div></div>
        <div class="upload-zone" onclick="document.getElementById('menu-file').click()" id="upload-zone">
          <input type="file" id="menu-file" accept=".txt,.pdf,.jpg,.png,.jpeg" onchange="handleMenuUpload(this)">
          <div style="font-size:20px;margin-bottom:6px">📄</div>
          <div style="font-size:12px;font-weight:500;color:var(--ink2)">Upload menu file</div>
          <div style="font-size:11px;color:var(--ink4);margin-top:2px">.txt · .pdf · .jpg · .png</div>
        </div>
        <div style="padding:0 16px 12px">
          <div style="font-size:11px;color:var(--ink4);margin-bottom:6px">Test menu AI:</div>
          <div style="display:flex;gap:6px">
            <input id="menu-q" class="scan-input" style="margin:0" placeholder="Ask about menu...">
            <button class="btn btn-primary btn-sm" onclick="askMenu()">Ask</button>
          </div>
          <div id="menu-answer" style="display:none;margin-top:8px;font-size:12px;color:var(--ink2);background:var(--surface2);border-radius:7px;padding:8px 10px;line-height:1.5"></div>
        </div>
      </div>

    </div>
  </div>

  <!-- Revenue chart -->
  <div class="card" style="margin-bottom:14px">
    <div class="ch"><div class="ctitle">Revenue &amp; Order Trend (Last 7 Days)</div></div>
    <div style="padding:14px 16px 10px;position:relative;height:160px">
      <canvas id="trend-chart"></canvas>
    </div>
  </div>

</main>
</div>

<!-- Order Detail Panel -->
<div class="detail-panel" id="detail-panel">
  <button class="dp-close" onclick="closeDetail()">✕</button>
  <div id="detail-content"></div>
</div>

<!-- Toast -->
<div class="toast" id="toast"></div>

<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.js"></script>
<script>
const API='';
let allOrders=[], activeStatus='all', activeSource='', trendChart=null;

function toast(msg,type='ok'){
  const t=document.getElementById('toast');
  t.textContent=msg;
  t.style.background=type==='err'?'var(--red)':type==='warn'?'#c47c00':'var(--ink)';
  t.classList.add('show');
  setTimeout(()=>t.classList.remove('show'),3000);
}

function updateClock(){
  document.getElementById('clock').textContent=new Date().toLocaleTimeString('de-DE',{hour:'2-digit',minute:'2-digit',second:'2-digit'});
}
setInterval(updateClock,1000); updateClock();

// ── Load all data ─────────────────────────────────────────────────────────────
async function loadAll(){
  try{
    const [ordRes,anlRes]=await Promise.all([
      fetch(API+'/orders?limit=200'),
      fetch(API+'/analytics')
    ]);
    allOrders=await ordRes.json();
    const anl=await anlRes.json();
    renderKPIs(anl);
    renderTable();
    renderFeed();
    renderSrcBars(anl);
    renderTrend(allOrders);
    updateNavBadges();
    document.getElementById('last-sync').textContent='Live · '+new Date().toLocaleTimeString('de-DE',{hour:'2-digit',minute:'2-digit'});
    document.getElementById('nav-sync').textContent='Synced';
  }catch(e){
    document.getElementById('last-sync').textContent='Connection error';
    toast('API unreachable','err');
  }
}

// ── KPIs ──────────────────────────────────────────────────────────────────────
function renderKPIs(anl){
  const t=anl.today||{};
  document.getElementById('kpi-today').textContent=t.total||0;
  document.getElementById('kpi-today-rev').textContent='€'+(t.revenue||0).toFixed(2)+' revenue';
  document.getElementById('kpi-prep').textContent=allOrders.filter(o=>o.status==='preparing').length;
  document.getElementById('kpi-ofd').textContent=allOrders.filter(o=>o.status==='out_for_delivery').length;
  const today=new Date().toISOString().slice(0,10);
  document.getElementById('kpi-woo').textContent=allOrders.filter(o=>o.source==='woocommerce'&&o.created_at.slice(0,10)===today).length;
  document.getElementById('kpi-tg').textContent=allOrders.filter(o=>o.source==='telegram'&&o.created_at.slice(0,10)===today).length;
}

// ── Orders table ──────────────────────────────────────────────────────────────
function setFilter(el,status){
  document.querySelectorAll('#filter-chips .chip').forEach(c=>c.classList.remove('active'));
  el.classList.add('active');
  activeStatus=status;
  renderTable();
}
function filterStatus(s){
  activeStatus=s;
  document.querySelectorAll('#filter-chips .chip').forEach(c=>{
    c.classList.toggle('active',c.textContent.toLowerCase().replace(' ','_')===s||(s==='all'&&c.textContent==='All'));
  });
  renderTable();
}
function filterSource(s){
  activeSource=s;
  document.getElementById('source-filter').value=s;
  loadOrders();
}
async function loadOrders(){
  activeSource=document.getElementById('source-filter').value;
  renderTable();
}

function renderTable(){
  let filtered=allOrders;
  if(activeStatus!=='all') filtered=filtered.filter(o=>o.status===activeStatus);
  if(activeSource) filtered=filtered.filter(o=>o.source===activeSource);

  if(!filtered.length){
    document.getElementById('orders-tbody').innerHTML='<tr><td colspan="9" class="empty">No orders match this filter</td></tr>';
    return;
  }

  document.getElementById('orders-tbody').innerHTML=filtered.slice(0,60).map(o=>{
    const srcBadge=srcBadgeHtml(o.source);
    const statusBadge=`<span class="badge bs-${o.status}">${o.status.replace('_',' ')}</span>`;
    const items=parseItems(o.items);
    const itemSummary=items.slice(0,2).map(i=>i.name.split(' ').slice(0,2).join(' ')).join(', ')+(items.length>2?` +${items.length-2}`:'');
    const timeStr=new Date(o.created_at).toLocaleTimeString('de-DE',{hour:'2-digit',minute:'2-digit'});
    const pri=o.ai_priority==='high'?'🔴 ':o.ai_priority==='urgent'?'⚡ ':'';
    return`<tr onclick="openDetail('${o.order_ref}')" style="cursor:pointer">
      <td><div class="iname">${pri}${o.order_ref}</div><div class="isub">${o.order_type}</div></td>
      <td>${srcBadge}</td>
      <td><div class="iname" style="max-width:110px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${o.customer_name}</div><div class="isub">${o.customer_phone||''}</div></td>
      <td><span class="badge b-api">${o.order_type}</span></td>
      <td style="max-width:140px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--ink3)">${itemSummary}</td>
      <td><span class="mv">€${(o.total_amount||0).toFixed(2)}</span></td>
      <td>${statusBadge}</td>
      <td><span class="mv">${timeStr}</span></td>
      <td onclick="event.stopPropagation()">
        <select class="sel" style="font-size:10.5px" onchange="updateStatus('${o.order_ref}',this.value,this)">
          ${['received','confirmed','preparing','ready','out_for_delivery','delivered','cancelled'].map(s=>`<option value="${s}"${s===o.status?' selected':''}>${s.replace('_',' ')}</option>`).join('')}
        </select>
      </td>
    </tr>`;
  }).join('');
}

function srcBadgeHtml(src){
  const map={woocommerce:'b-woo',telegram:'b-tg',phone:'b-phone',walkin:'b-walkin'};
  const cls=map[src]||'b-api';
  const icons={woocommerce:'🌐',telegram:'📱',phone:'📞',walkin:'🚶',api:'⚙️'};
  return`<span class="badge ${cls}">${icons[src]||'📋'} ${src}</span>`;
}

function parseItems(items){
  if(Array.isArray(items)) return items;
  try{ return JSON.parse(items); }catch(e){ return []; }
}

// ── Feed ──────────────────────────────────────────────────────────────────────
function renderFeed(){
  const recent=allOrders.slice(0,8);
  document.getElementById('feed-count').textContent=recent.length+' recent';
  if(!recent.length){document.getElementById('order-feed').innerHTML='<div class="empty">No orders yet</div>';return;}
  document.getElementById('order-feed').innerHTML=recent.map(o=>{
    const icon={woocommerce:'🌐',telegram:'📱',phone:'📞',walkin:'🚶'}[o.source]||'📋';
    const icls={woocommerce:'ai-woo',telegram:'ai-tg'}[o.source]||'ai-urgent';
    const t=new Date(o.created_at).toLocaleTimeString('de-DE',{hour:'2-digit',minute:'2-digit'});
    const items=parseItems(o.items);
    const summary=items.slice(0,2).map(i=>i.name.split(' ').slice(0,2).join(' ')).join(', ');
    return`<div class="al-row" onclick="openDetail('${o.order_ref}')">
      <div class="al-icon ${icls}">${icon}</div>
      <div style="flex:1;min-width:0">
        <div class="al-text"><b>${o.customer_name}</b> · €${(o.total_amount||0).toFixed(2)}</div>
        <div class="al-meta">${summary} · ${o.order_type} · ${t}</div>
      </div>
      <span class="badge bs-${o.status}" style="font-size:10px">${o.status.replace('_',' ')}</span>
    </div>`;
  }).join('');
}

// ── Source bars ───────────────────────────────────────────────────────────────
function renderSrcBars(anl){
  const bs=anl.all_time?.by_source||{};
  const total=Object.values(bs).reduce((a,b)=>a+b,0)||1;
  document.getElementById('src-total').textContent=total+' total orders';
  const colors={woocommerce:'var(--purple)',telegram:'var(--blue)',phone:'var(--amber)',walkin:'var(--green)',api:'var(--ink4)'};
  document.getElementById('src-bars').innerHTML=Object.entries(bs).sort((a,b)=>b[1]-a[1]).map(([src,cnt])=>`
    <div class="bar-row">
      <div class="bar-lbl">${src}</div>
      <div class="bar-tr"><div class="bar-f" style="width:${Math.round(cnt/total*100)}%;background:${colors[src]||'var(--ink3)'}"></div></div>
      <div class="bar-v">${cnt}</div>
    </div>`).join('');
  document.getElementById('nb-woo').textContent=bs.woocommerce||0;
  document.getElementById('nb-tg').textContent=bs.telegram||0;
}

// ── Trend chart ───────────────────────────────────────────────────────────────
function renderTrend(orders){
  const days=[];
  for(let i=6;i>=0;i--){
    const d=new Date(); d.setDate(d.getDate()-i);
    days.push(d.toISOString().slice(0,10));
  }
  const rev=days.map(d=>orders.filter(o=>o.created_at.slice(0,10)===d).reduce((s,o)=>s+(o.total_amount||0),0));
  const cnts=days.map(d=>orders.filter(o=>o.created_at.slice(0,10)===d).length);
  const labels=days.map(d=>{const dt=new Date(d);return dt.toLocaleDateString('de-DE',{weekday:'short',day:'numeric'});});

  if(trendChart) trendChart.destroy();
  trendChart=new Chart(document.getElementById('trend-chart'),{
    data:{labels,datasets:[
      {type:'bar',label:'Revenue €',data:rev,backgroundColor:'rgba(24,96,204,0.18)',borderColor:'#1860cc',borderWidth:1.5,yAxisID:'y'},
      {type:'line',label:'Orders',data:cnts,borderColor:'#1a9e5c',backgroundColor:'transparent',borderWidth:2,pointRadius:3,tension:.4,yAxisID:'y2'},
    ]},
    options:{
      responsive:true,maintainAspectRatio:false,
      plugins:{legend:{display:false}},
      scales:{
        x:{ticks:{font:{size:10},color:'#9ca0b0'},grid:{display:false}},
        y:{ticks:{font:{size:10},color:'#9ca0b0',callback:v=>'€'+v},grid:{color:'rgba(0,0,0,.04)',lineWidth:.5},position:'left'},
        y2:{ticks:{font:{size:10},color:'#9ca0b0'},grid:{display:false},position:'right'},
      }
    }
  });
}

// ── Nav badges ────────────────────────────────────────────────────────────────
function updateNavBadges(){
  document.getElementById('nb-prep').textContent=allOrders.filter(o=>o.status==='preparing').length;
  document.getElementById('nb-ready').textContent=allOrders.filter(o=>o.status==='ready').length;
  document.getElementById('nb-ofd').textContent=allOrders.filter(o=>o.status==='out_for_delivery').length;
}

// ── Order detail panel ────────────────────────────────────────────────────────
function openDetail(ref){
  const o=allOrders.find(x=>x.order_ref===ref);
  if(!o) return;
  const items=parseItems(o.items);
  const itemHtml=items.map(i=>`<div style="display:flex;justify-content:space-between;padding:5px 0;border-bottom:1px solid var(--surface2);font-size:12px">
    <span>${i.name} ×${i.qty||1}</span><span style="font-family:'DM Mono',monospace">€${((i.price||0)*(i.qty||1)).toFixed(2)}</span>
  </div>`).join('');
  document.getElementById('detail-content').innerHTML=`
    <div style="padding-right:30px">
      <div style="font-size:16px;font-weight:600;margin-bottom:4px">${o.order_ref}</div>
      <div style="font-size:11px;color:var(--ink3);margin-bottom:14px">${new Date(o.created_at).toLocaleString('de-DE')}</div>
      ${srcBadgeHtml(o.source)} <span class="badge bs-${o.status}" style="margin-left:5px">${o.status.replace('_',' ')}</span>
      <div style="margin-top:14px;padding:10px 12px;background:var(--surface2);border-radius:8px">
        <div style="font-size:11px;color:var(--ink4);margin-bottom:4px">CUSTOMER</div>
        <div style="font-weight:500">${o.customer_name}</div>
        <div style="font-size:12px;color:var(--ink3)">${o.customer_phone||''}</div>
        <div style="font-size:12px;color:var(--ink3)">${o.customer_email||''}</div>
        ${o.delivery_address?`<div style="font-size:12px;color:var(--ink3);margin-top:4px">📍 ${o.delivery_address}</div>`:''}
      </div>
      <div style="margin-top:12px">
        <div style="font-size:11px;color:var(--ink4);margin-bottom:6px">ORDER ITEMS</div>
        ${itemHtml}
        <div style="display:flex;justify-content:space-between;padding:7px 0;font-weight:600;font-size:13px">
          <span>Total</span><span>€${(o.total_amount||0).toFixed(2)}</span>
        </div>
      </div>
      ${o.kitchen_notes?`<div style="margin-top:10px;padding:8px 10px;background:var(--amber-bg);border:1px solid var(--amber-bd);border-radius:7px;font-size:11.5px;color:var(--amber)">🍳 ${o.kitchen_notes}</div>`:''}
      <div style="margin-top:14px">
        <div style="font-size:11px;color:var(--ink4);margin-bottom:6px">UPDATE STATUS</div>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          ${['confirmed','preparing','ready','out_for_delivery','delivered','cancelled'].map(s=>`
            <button class="btn btn-ghost btn-sm ${s===o.status?'btn-primary':''}" onclick="updateStatus('${o.order_ref}','${s}',this)">${s.replace('_',' ')}</button>
          `).join('')}
        </div>
      </div>
    </div>`;
  document.getElementById('detail-panel').classList.add('open');
}
function closeDetail(){
  document.getElementById('detail-panel').classList.remove('open');
}

// ── Update status ─────────────────────────────────────────────────────────────
async function updateStatus(ref, status, el){
  try{
    const res=await fetch(API+`/orders/${ref}/status`,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({status})});
    if(res.ok){ toast(`${ref} → ${status}`); await loadAll(); closeDetail(); }
    else toast('Status update failed','err');
  }catch(e){ toast('Error: '+e.message,'err'); }
}

// ── Menu upload ───────────────────────────────────────────────────────────────
function openMenuUpload(){ document.getElementById('menu-file').click(); }
async function handleMenuUpload(input){
  const file=input.files[0]; if(!file) return;
  const zone=document.getElementById('upload-zone');
  zone.querySelector('div:nth-child(2)').textContent='Uploading & indexing...';
  toast('Uploading menu — AI indexing...');
  const fd=new FormData(); fd.append('file',file);
  try{
    const res=await fetch(API+'/menu/upload',{method:'POST',body:fd});
    const data=await res.json();
    if(data.error) toast('Upload error: '+data.error,'err');
    else toast(`Menu indexed! ${data.chunks_indexed} chunks`);
  }catch(e){ toast('Upload failed: '+e.message,'err'); }
  zone.querySelector('div:nth-child(2)').textContent='Upload menu file';
  input.value='';
}

async function askMenu(){
  const q=document.getElementById('menu-q').value.trim(); if(!q) return;
  const box=document.getElementById('menu-answer');
  box.style.display='block'; box.textContent='Thinking...';
  try{
    const res=await fetch(API+'/menu/query',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({question:q})});
    const data=await res.json();
    box.textContent=data.answer||'No answer';
  }catch(e){ box.textContent='Error: '+e.message; }
}

// ── Manual order ──────────────────────────────────────────────────────────────
function openManualOrder(){
  const name=prompt('Customer name:'); if(!name) return;
  const phone=prompt('Phone number:') || '';
  const type=prompt('Order type (delivery/takeaway/dine_in):') || 'dine_in';
  const itemInput=prompt('Items (format: "Butter Chicken x2, Garlic Naan x3"):') || '';
  if(!itemInput) return;
  const items=itemInput.split(',').map(s=>{
    const m=s.trim().match(/(.+?)\s*[xX×]?\s*(\d+)$/);
    return m?{name:m[1].trim(),qty:parseInt(m[2]),price:0}:{name:s.trim(),qty:1,price:0};
  });
  const address=type==='delivery'?prompt('Delivery address:'):'';
  fetch(API+'/orders',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
    customer_name:name,customer_phone:phone,order_type:type,items,delivery_address:address,source:'phone'
  })}).then(r=>r.json()).then(d=>{
    if(d.order_ref){ toast('Order created: '+d.order_ref); loadAll(); }
    else toast(d.detail||'Error creating order','err');
  }).catch(e=>toast('Error: '+e.message,'err'));
}

// ── Init ──────────────────────────────────────────────────────────────────────
loadAll();
setInterval(loadAll, 30000);
</script>
</body>
</html>"""


def _order_dict(o: Order) -> dict:
    return {
        "id": o.id, "order_ref": o.order_ref, "source": o.source,
        "woo_order_id": o.woo_order_id,
        "customer_name": o.customer_name, "customer_phone": o.customer_phone,
        "customer_email": o.customer_email, "order_type": o.order_type,
        "items": o.items, "subtotal": o.subtotal,
        "delivery_fee": o.delivery_fee, "total_amount": o.total_amount,
        "delivery_address": o.delivery_address, "status": o.status,
        "kitchen_notes": o.kitchen_notes, "ai_priority": o.ai_priority,
        "allergen_flags": o.allergen_flags, "payment_method": o.payment_method,
        "telegram_chat_id": o.telegram_chat_id,
        "estimated_ready": o.estimated_ready.isoformat() if o.estimated_ready else None,
        "estimated_delivery": o.estimated_delivery.isoformat() if o.estimated_delivery else None,
        "created_at": o.created_at.isoformat(), "updated_at": o.updated_at.isoformat(),
    }


@app.get("/health")
def health():
    return {"status": "ok", "service": "Rooh Orders v2", "time": datetime.utcnow().isoformat()}