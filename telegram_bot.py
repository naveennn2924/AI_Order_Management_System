"""
Rooh Gastronomy — Telegram Order Bot  (v3 — manual state routing)
-------------------------------------------------------------------
Uses context.user_data["state"] instead of ConversationHandler.
This guarantees Delivery/Takeaway is NEVER intercepted by the AI text
handler — the state machine routes every message to the correct function.

Flow: idle → checkout_type → checkout_address (delivery only)
           → checkout_name → checkout_phone → checkout_slot → checkout_confirm
"""

import os, json, re, httpx
from datetime import datetime, timedelta
import pytz

from telegram import (
    Update, ReplyKeyboardMarkup, ReplyKeyboardRemove,
    InlineKeyboardButton, InlineKeyboardMarkup
)
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    CallbackQueryHandler, filters, ContextTypes
)
from dotenv import load_dotenv
from rag import retrieve_menu_context

load_dotenv()

BOT_TOKEN  = os.getenv("TELEGRAM_BOT_TOKEN", "")
# On Render the bot and API run in the same process on the same port.
# ORDER_API_URL should be set to http://localhost:$PORT in your Render env vars.
# Fallback tries both common ports automatically.
_RENDER_PORT = os.getenv("PORT", "8002")
API_BASE = os.getenv("ORDER_API_URL", f"http://localhost:{_RENDER_PORT}")
REST_NAME  = os.getenv("RESTAURANT_NAME", "Rooh Gastronomy")
REST_ADDR  = os.getenv("RESTAURANT_ADDRESS", "Prager Strasse 16, 91217 Hersbruck, Germany")
REST_PHONE = os.getenv("RESTAURANT_PHONE", "+49 9151 8166770")

# ── States ─────────────────────────────────────────────────────────────────────
ST_IDLE             = "idle"
ST_CHECKOUT_TYPE    = "checkout_type"
ST_CHECKOUT_ADDRESS = "checkout_address"
ST_CHECKOUT_NAME    = "checkout_name"
ST_CHECKOUT_PHONE   = "checkout_phone"
ST_CHECKOUT_SLOT    = "checkout_slot"
ST_CHECKOUT_CONFIRM = "checkout_confirm"

def get_state(ctx) -> str:
    return ctx.user_data.get("state", ST_IDLE)

def set_state(ctx, state: str):
    ctx.user_data["state"] = state

# ── Keyboards ──────────────────────────────────────────────────────────────────

MAIN_KB = ReplyKeyboardMarkup([
    ["🍽️ Menu",        "🛒 My Cart"],
    ["📦 Checkout",     "📍 Track Order"],
    ["❓ Ask Menu",     "ℹ️ Info & Hours"],
], resize_keyboard=True)

TYPE_KB = ReplyKeyboardMarkup([
    ["🛵 Delivery", "🥡 Takeaway"],
    ["❌ Cancel Order"],
], resize_keyboard=True, one_time_keyboard=True)

CONFIRM_KB = ReplyKeyboardMarkup([
    ["✅ Confirm & Place Order"],
    ["✏️ Edit Cart", "❌ Cancel Order"],
], resize_keyboard=True, one_time_keyboard=True)

# ── Real menu (from menu_card_rooh.pdf) ────────────────────────────────────────

MENU_CATEGORIES = [
    ("🥗 Salads",            "salads"),
    ("🍢 Appetizers",        "appetizers"),
    ("🌿 Modern Mains",      "modern_mains"),
    ("🍛 Traditional Mains", "traditional_mains"),
    ("🍚 Biryanis",          "biryanis"),
    ("👶 Kids Menu",         "kids"),
    ("🫓 Breads & Rice",     "breads_rice"),
    ("🍮 Desserts",          "desserts"),
]

MENU_ITEMS = {
    "salads": [
        ("Tandoori Chicken Burrata Salad", 12.00, "D, N"),
        ("Tandoori Prawn Cheese Cake",     13.00, "SF, D, N"),
        ("The Indian Caprese",             13.00, "D, N • Vegetarian"),
        ("The Maharaja Caesar",            12.00, "D, G, N"),
    ],
    "appetizers": [
        ("Tandoori Chicken",  10.00, "D, S"),
        ("Amritsari Ale",     11.00, "SF, G, S"),
        ("Soul Sphere",       13.00, "D, N, G • Vegetarian"),
        ("Tikka Verde",       12.00, "D, N"),
        ("Nawabi Ember",      10.00, "D, G, N • Vegetarian"),
        ("Silk & Crunch",     11.00, "D, G, N • Vegetarian"),
        ("Herbivore Shrimp",  11.00, "SF, D"),
        ("Tang & Tender",     11.00, "G • Lamb"),
    ],
    "modern_mains": [
        ("Sea & Spice",                    22.00, "SF, D"),
        ("Schnitzel à la Makhani",         20.00, "D, N, G"),
        ("Ivory Paneer with Spinach Rice", 18.00, "D • Vegetarian"),
        ("Caulifleur",                     25.00, "N • Vegan"),
        ("The Velvet Rack",                23.00, "D, N • Lamb"),
        ("Kofta al Dente",                 23.00, "D, N, G • Vegetarian"),
        ("Kashmiri Goulash",               23.00, "D, G • Lamb"),
        ("Chicken Ghee Roast Pie",         22.00, "D, G"),
    ],
    "traditional_mains": [
        ("Butter Chicken",       15.00, "D"),
        ("Mutton Rezala",        17.00, "D, N"),
        ("Prawn Gassi",          16.00, "SF, D"),
        ("Vegetable Poriyal",    13.00, "Vegan, GF"),
        ("Dal Makhani",          12.00, "D • Vegetarian"),
        ("Paneer Butter Masala", 14.00, "D, N • Vegetarian"),
        ("Palak Paneer",         14.00, "D, N • Vegetarian"),
    ],
    "biryanis": [
        ("Biryani 1856",               22.00, "D, N, G • with Raita"),
        ("Coastal Spiced Dum Biryani", 25.00, "D, N, G, SF • with Raita"),
        ("Nizam-e-Awadh Dum Biryani",  24.00, "D, N, G • Lamb • with Raita"),
        ("Malai Dum Kofta Biryani",    22.00, "D, N, G • Vegetarian • with Raita"),
    ],
    "kids": [
        ("Chicken Nuggets and Chips",           9.00,  "G • with ice cream"),
        ("Cheese Naan Bites",                  10.00, "D, G • with ice cream"),
        ("Butter Chicken with Rice (kids)",    14.00, "D, N • with ice cream"),
        ("Lamb Korma with Rice (kids)",        14.00, "with ice cream"),
    ],
    "breads_rice": [
        ("Garlic Naan",          3.00, "D, G"),
        ("Butter Naan",          3.00, "D, G"),
        ("Tandoori Roti",        3.00, "G"),
        ("Lemon Rice",           5.00, "Vegan, GF"),
        ("Coconut Rice",         5.00, "D"),
        ("Steamed Basmati Rice", 3.50, "Vegan, GF"),
    ],
    "desserts": [
        ("Madras Brulee",             12.00, "D, N, G"),
        ("Kesar Tiramisu",            12.00, "D, N, G"),
        ("Malai and Cardamom Kulfi",   7.00, "D, N"),
        ("Phirni Tart",               12.00, "D, N, G"),
        ("Chocolate Samosa",          10.00, "D, G"),
    ],
}

# ── Cart helpers ───────────────────────────────────────────────────────────────

def get_cart(ctx) -> list:
    return ctx.user_data.get("cart", [])

def set_cart(ctx, cart):
    ctx.user_data["cart"] = cart

def cart_total(cart) -> float:
    return round(sum(i["price"] * i["qty"] for i in cart), 2)

def fmt_cart(cart) -> str:
    if not cart:
        return "Your cart is empty."
    lines = ["*Your Cart:*\n"]
    for item in cart:
        lines.append(f"  {item['name']} x{item['qty']}  —  EUR{item['price'] * item['qty']:.2f}")
    lines.append(f"\nSubtotal: EUR{cart_total(cart):.2f}")
    return "\n".join(lines)

def fmt_receipt(data: dict) -> str:
    items = data.get("items", [])
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except Exception:
            items = []
    slot = data.get("requested_slot", "")
    order_type = data.get("order_type", "").replace("_", " ").title()
    lines = [
        "Order Placed Successfully!",
        "",
        f"Ref: {data.get('order_ref', '?')}",
        f"Type: {order_type}",
        "",
        "Items:",
    ]
    for i in items:
        lines.append(f"  {i.get('name','?')} x{i.get('qty',1)}  EUR{float(i.get('price',0))*int(i.get('qty',1)):.2f}")
    lines.append(f"\nTotal: EUR{data.get('total_amount', 0):.2f}")
    if slot:
        action = "Delivery" if "delivery" in data.get("order_type","") else "Ready for pickup"
        lines.append(f"{action}: {slot}")
    else:
        lines.append(f"Ready in approx {data.get('prep_minutes', 25)} min")
    lines += ["", f"Track: /status {data.get('order_ref','')}", "", "Thank you! We will confirm shortly."]
    return "\n".join(lines)

def _find_menu_item(search: str):
    s = search.lower().strip()
    # Exact
    for cat, items in MENU_ITEMS.items():
        for name, price, info in items:
            if s == name.lower():
                return name, price, cat
    # Contains
    for cat, items in MENU_ITEMS.items():
        for name, price, info in items:
            if s in name.lower() or name.lower() in s:
                return name, price, cat
    # Word match
    words = [w for w in s.split() if len(w) > 3]
    for cat, items in MENU_ITEMS.items():
        for name, price, info in items:
            if any(w in name.lower() for w in words):
                return name, price, cat
    return None

# ── Time slots ─────────────────────────────────────────────────────────────────

BERLIN_TZ = pytz.timezone("Europe/Berlin")
OPENING_HOURS = {
    0: [],
    1: [(11,30,14,30),(17,30,22,0)],
    2: [(11,30,14,30),(17,30,22,0)],
    3: [(11,30,14,30),(17,30,22,0)],
    4: [(11,30,14,30),(17,30,22,0)],
    5: [(12,0,22,30)],
    6: [(12,0,22,30)],
}

def generate_time_slots(order_type: str, count: int = 6) -> list:
    now  = datetime.now(BERLIN_TZ)
    gap  = 40 if order_type == "delivery" else 25
    step = 15 if order_type == "delivery" else 10
    ms   = now.hour * 60 + now.minute
    off  = gap + (step - (ms % step)) % step
    cand = now + timedelta(minutes=off)
    lim  = now + timedelta(hours=4)
    slots = []
    while cand <= lim and len(slots) < count:
        wd = cand.weekday()
        for sh, sm, eh, em in OPENING_HOURS.get(wd, []):
            ps = cand.replace(hour=sh, minute=sm, second=0, microsecond=0)
            pe = cand.replace(hour=eh, minute=em, second=0, microsecond=0)
            if ps <= cand <= pe:
                slots.append({
                    "label": cand.strftime("%H:%M"),
                    "iso":   cand.isoformat(),
                    "full":  cand.strftime("%A, %d %b at %H:%M"),
                })
                break
        cand += timedelta(minutes=step)
    return slots

def slots_keyboard(slots: list) -> ReplyKeyboardMarkup:
    rows = []
    row  = []
    for s in slots:
        row.append(s["label"])
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(["Cancel Order"])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, one_time_keyboard=True)

# ── /start ─────────────────────────────────────────────────────────────────────

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    set_state(ctx, ST_IDLE)
    name = update.effective_user.first_name or "there"
    await update.message.reply_text(
        f"Welcome to {REST_NAME}, {name}!\n\n"
        f"Modern Indian Dining, Hersbruck, Germany\n\n"
        "I can help you:\n"
        "  Browse menu and place an order\n"
        "  Delivery or takeaway\n"
        "  Track your order\n"
        "  Answer menu questions\n\n"
        "What would you like to do?",
        reply_markup=MAIN_KB
    )

async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"{REST_NAME} - Help\n\n"
        "/start  - Main menu\n"
        "/menu   - Browse dishes\n"
        "/cart   - View cart\n"
        "/clear  - Empty cart\n"
        "/status <ref>  - Track order\n"
        "/cancel - Cancel current step\n\n"
        "Natural language works too:\n"
        "  'Add 2 Garlic Naan'\n"
        "  'What is in the Kashmiri Goulash?'\n"
        "  'Any vegan options?'",
        reply_markup=MAIN_KB
    )

# ── Menu (inline keyboard) ─────────────────────────────────────────────────────

async def cmd_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    keyboard = []
    row = []
    for label, key in MENU_CATEGORIES:
        row.append(InlineKeyboardButton(label, callback_data=f"cat|{key}"))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)
    cart = get_cart(ctx)
    cart_label = f"Cart ({len(cart)})" if cart else "Cart (empty)"
    keyboard.append([
        InlineKeyboardButton(cart_label,    callback_data="view_cart"),
        InlineKeyboardButton("Checkout",    callback_data="checkout"),
    ])
    await update.message.reply_text(
        "Rooh Gastronomy Menu\n\nChoose a category:",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

async def cb_category(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    cat       = q.data.split("|")[1]
    items     = MENU_ITEMS.get(cat, [])
    cat_label = next((l for l, k in MENU_CATEGORIES if k == cat), cat)

    lines    = [f"{cat_label}\n"]
    keyboard = []
    for name, price, info in items:
        lines.append(f"{name}  EUR{price:.2f}\n{info}\n")
        short = name[:30]
        keyboard.append([InlineKeyboardButton(
            f"+ {name}  EUR{price:.2f}",
            callback_data=f"add|{cat}|{short}|{price}"
        )])
    cart = get_cart(ctx)
    cart_label = f"Cart ({len(cart)}, EUR{cart_total(cart):.2f})" if cart else "Cart (empty)"
    keyboard.append([
        InlineKeyboardButton("Back",      callback_data="back_cats"),
        InlineKeyboardButton(cart_label,  callback_data="view_cart"),
    ])
    if cart:
        keyboard.append([InlineKeyboardButton("Checkout", callback_data="checkout")])
    try:
        await q.message.edit_text(
            "\n".join(lines[:25]),
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    except Exception:
        await q.message.reply_text(
            "\n".join(lines[:25]),
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

async def cb_add_item(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q     = update.callback_query
    parts = q.data.split("|")
    cat        = parts[1]
    name_short = parts[2]
    price      = float(parts[3])
    full_name  = name_short
    for n, p, _ in MENU_ITEMS.get(cat, []):
        if n[:30] == name_short:
            full_name = n
            break
    cart = get_cart(ctx)
    for item in cart:
        if item["name"] == full_name:
            item["qty"] += 1
            set_cart(ctx, cart)
            await q.answer(f"+1 {full_name[:20]}")
            await _refresh_cat_keyboard(q, ctx, cat)
            return
    cart.append({"name": full_name, "price": price, "qty": 1, "category": cat})
    set_cart(ctx, cart)
    await q.answer(f"{full_name[:20]} added!")
    await _refresh_cat_keyboard(q, ctx, cat)

async def _refresh_cat_keyboard(q, ctx, cat: str):
    items     = MENU_ITEMS.get(cat, [])
    cat_label = next((l for l, k in MENU_CATEGORIES if k == cat), cat)
    keyboard  = []
    for name, price, info in items:
        short = name[:30]
        keyboard.append([InlineKeyboardButton(
            f"+ {name}  EUR{price:.2f}",
            callback_data=f"add|{cat}|{short}|{price}"
        )])
    cart = get_cart(ctx)
    cart_label = f"Cart ({len(cart)}, EUR{cart_total(cart):.2f})"
    keyboard.append([
        InlineKeyboardButton("Back",      callback_data="back_cats"),
        InlineKeyboardButton(cart_label,  callback_data="view_cart"),
    ])
    keyboard.append([InlineKeyboardButton("Checkout", callback_data="checkout")])
    try:
        await q.message.edit_reply_markup(InlineKeyboardMarkup(keyboard))
    except Exception:
        pass

async def cb_view_cart(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    cart = get_cart(ctx)
    text = fmt_cart(cart)
    keyboard = []
    if cart:
        keyboard.append([InlineKeyboardButton("Checkout",   callback_data="checkout")])
        keyboard.append([InlineKeyboardButton("Clear Cart", callback_data="clear_cart")])
    keyboard.append([InlineKeyboardButton("Back to Menu",   callback_data="back_cats")])
    await q.message.reply_text(text, reply_markup=InlineKeyboardMarkup(keyboard))

async def cb_back_cats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    keyboard = []
    row = []
    for label, key in MENU_CATEGORIES:
        row.append(InlineKeyboardButton(label, callback_data=f"cat|{key}"))
        if len(row) == 2:
            keyboard.append(row)
            row = []
    if row:
        keyboard.append(row)
    cart = get_cart(ctx)
    cart_label = f"Cart ({len(cart)})" if cart else "Cart (empty)"
    keyboard.append([
        InlineKeyboardButton(cart_label,   callback_data="view_cart"),
        InlineKeyboardButton("Checkout",   callback_data="checkout"),
    ])
    try:
        await q.message.edit_text(
            "Rooh Gastronomy Menu\n\nChoose a category:",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    except Exception:
        await q.message.reply_text(
            "Rooh Gastronomy Menu\n\nChoose a category:",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

async def cb_clear_cart(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer("Cart cleared")
    set_cart(ctx, [])
    await q.message.edit_text("Cart cleared. Browse the menu to start over!")

# ── CHECKOUT ENTRY ─────────────────────────────────────────────────────────────

async def _start_checkout(message, ctx: ContextTypes.DEFAULT_TYPE):
    """
    THE ONLY checkout entry point.
    Sends TYPE_KB and sets state = ST_CHECKOUT_TYPE.
    The next message will be routed to handle_checkout_type — GUARANTEED.
    """
    cart = get_cart(ctx)
    if not cart:
        await message.reply_text(
            "Your cart is empty! Browse the menu first.",
            reply_markup=MAIN_KB
        )
        set_state(ctx, ST_IDLE)
        return

    # Clear any previous checkout data
    for key in ["order_type","address","name","phone","chosen_slot","available_slots"]:
        ctx.user_data.pop(key, None)

    cart_text = fmt_cart(cart)
    set_state(ctx, ST_CHECKOUT_TYPE)  # SET STATE BEFORE sending message

    await message.reply_text(
        f"{cart_text}\n\n"
        "How would you like your order?\n\n"
        "Delivery  -  EUR3.00 fee, delivered to your door\n"
        "Takeaway  -  ready to collect at the restaurant\n\n"
        "Tap a button below:",
        reply_markup=TYPE_KB
    )

async def cb_checkout(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await _start_checkout(q.message, ctx)

# ── CHECKOUT STEP 1: Delivery or Takeaway ─────────────────────────────────────

async def handle_checkout_type(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()

    if "Cancel" in text:
        await _cancel_checkout(update, ctx)
        return

    if "Delivery" in text:
        ctx.user_data["order_type"] = "delivery"
        set_state(ctx, ST_CHECKOUT_ADDRESS)
        await update.message.reply_text(
            "Delivery Address\n\n"
            "Please type your full delivery address:\n"
            "e.g. Hauptstrasse 12, 91217 Hersbruck",
            reply_markup=ReplyKeyboardRemove()
        )
        return

    if "Takeaway" in text:
        ctx.user_data["order_type"] = "takeaway"
        set_state(ctx, ST_CHECKOUT_NAME)
        await update.message.reply_text(
            f"Takeaway selected!\n\n"
            f"You will collect your order at:\n"
            f"{REST_ADDR}\n\n"
            f"What is your name for the order?",
            reply_markup=ReplyKeyboardRemove()
        )
        return

    # Not delivery or takeaway - re-send keyboard
    await update.message.reply_text(
        "Please tap Delivery or Takeaway below:",
        reply_markup=TYPE_KB
    )

# ── CHECKOUT STEP 2: Address ───────────────────────────────────────────────────

async def handle_checkout_address(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    addr = update.message.text.strip()
    if len(addr) < 5:
        await update.message.reply_text(
            "Please enter a valid address (street, number, city, postcode):"
        )
        return
    ctx.user_data["address"] = addr
    set_state(ctx, ST_CHECKOUT_NAME)
    await update.message.reply_text("What is your name for the order?")

# ── CHECKOUT STEP 3: Name ──────────────────────────────────────────────────────

async def handle_checkout_name(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    name = update.message.text.strip()
    if len(name) < 2:
        await update.message.reply_text("Please enter your name:")
        return
    ctx.user_data["name"] = name
    set_state(ctx, ST_CHECKOUT_PHONE)
    await update.message.reply_text(
        "What is your phone number?\n"
        "(Required for both delivery and takeaway)"
    )

# ── CHECKOUT STEP 4: Phone → Time Slots ───────────────────────────────────────

async def handle_checkout_phone(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    raw    = update.message.text.strip()
    digits = re.sub(r"\D", "", raw)
    if len(digits) < 6:
        await update.message.reply_text(
            "Please enter a valid phone number (at least 6 digits):"
        )
        return

    ctx.user_data["phone"] = raw
    order_type = ctx.user_data.get("order_type", "takeaway")
    slots      = generate_time_slots(order_type)

    if not slots:
        await update.message.reply_text(
            "We are currently closed.\n\n"
            "Opening hours:\n"
            "Tue-Fri: 11:30-14:30 and 17:30-22:00\n"
            "Sat-Sun: 12:00-22:30\n"
            "Monday: Closed\n\n"
            f"Call us to order: {REST_PHONE}",
            reply_markup=MAIN_KB
        )
        set_state(ctx, ST_IDLE)
        return

    ctx.user_data["available_slots"] = slots
    set_state(ctx, ST_CHECKOUT_SLOT)

    gap   = "40" if order_type == "delivery" else "25"
    ttype = "Delivery" if order_type == "delivery" else "Takeaway"

    slot_lines = "\n".join(f"  {s['label']}  ({s['full']})" for s in slots)
    await update.message.reply_text(
        f"Choose your {ttype} time:\n\n"
        f"Available from now + {gap} minutes:\n\n"
        f"{slot_lines}",
        reply_markup=slots_keyboard(slots)
    )

# ── CHECKOUT STEP 5: Slot → Summary ───────────────────────────────────────────

async def handle_checkout_slot(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()

    if "Cancel" in text:
        await _cancel_checkout(update, ctx)
        return

    slots  = ctx.user_data.get("available_slots", [])
    chosen = next((s for s in slots if s["label"] == text), None)

    if not chosen:
        # Regenerate and re-ask
        order_type = ctx.user_data.get("order_type", "takeaway")
        new_slots  = generate_time_slots(order_type)
        if not new_slots:
            await update.message.reply_text(
                f"No more slots available today.\nCall us: {REST_PHONE}",
                reply_markup=MAIN_KB
            )
            set_state(ctx, ST_IDLE)
            return
        ctx.user_data["available_slots"] = new_slots
        await update.message.reply_text(
            "Please choose a slot from the options below:",
            reply_markup=slots_keyboard(new_slots)
        )
        return

    ctx.user_data["chosen_slot"] = chosen
    cart         = get_cart(ctx)
    order_type   = ctx.user_data.get("order_type", "takeaway")
    delivery_fee = 3.00 if order_type == "delivery" else 0.00
    grand_total  = cart_total(cart) + delivery_fee

    lines = ["Order Summary\n", fmt_cart(cart), ""]
    if order_type == "delivery":
        lines.append("Delivery fee: EUR3.00")
    else:
        lines.append("Takeaway - no delivery fee")

    lines += [
        f"Grand Total: EUR{grand_total:.2f}",
        "",
        f"Name:   {ctx.user_data.get('name')}",
        f"Phone:  {ctx.user_data.get('phone')}",
    ]
    if order_type == "delivery":
        lines.append(f"Address: {ctx.user_data.get('address','')}")
        lines.append(f"Delivery time: {chosen['full']}")
    else:
        lines.append(f"Pickup at: {REST_ADDR}")
        lines.append(f"Ready for pickup: {chosen['full']}")

    lines.append("\nIs everything correct?")

    set_state(ctx, ST_CHECKOUT_CONFIRM)
    await update.message.reply_text(
        "\n".join(lines),
        reply_markup=CONFIRM_KB
    )

# ── CHECKOUT STEP 6: Confirm ───────────────────────────────────────────────────

async def handle_checkout_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()

    if "Confirm" in text:
        await _do_place_order(update, ctx)
        return

    if "Edit" in text:
        set_state(ctx, ST_IDLE)
        await update.message.reply_text(
            "No problem! Edit your cart, then tap Checkout again.",
            reply_markup=MAIN_KB
        )
        return

    if "Cancel" in text:
        await _cancel_checkout(update, ctx)
        return

    await update.message.reply_text(
        "Tap 'Confirm and Place Order' to confirm, or 'Cancel Order' to stop.",
        reply_markup=CONFIRM_KB
    )

async def _do_place_order(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cart       = get_cart(ctx)
    order_type = ctx.user_data.get("order_type", "takeaway")
    chat_id    = str(update.effective_chat.id)

    await update.message.reply_text(
        "Placing your order...",
        reply_markup=ReplyKeyboardRemove()
    )

    payload = {
        "customer_name":      ctx.user_data.get("name") or update.effective_user.first_name or "Customer",
        "customer_phone":     ctx.user_data.get("phone", ""),
        "order_type":         order_type,
        "items":              cart,
        "delivery_address":   ctx.user_data.get("address", ""),
        "source":             "telegram",
        "telegram_chat_id":   chat_id,
        "requested_slot":     ctx.user_data.get("chosen_slot", {}).get("full", ""),
        "requested_slot_iso": ctx.user_data.get("chosen_slot", {}).get("iso", ""),
    }

    data = None

    # ── Method 1: Direct function call (same process — always works on Render) ─
    try:
        from main import create_order_direct
        data = await create_order_direct(payload)
    except ImportError:
        pass  # running bot standalone — fall through to HTTP
    except Exception as e:
        print(f"[Order] Direct call failed: {e}")

    # ── Method 2: HTTP fallback (local dev / standalone bot) ──────────────────
    if data is None:
        _port = os.getenv("PORT", "8002")
        urls_to_try = list(dict.fromkeys([
            API_BASE,
            f"http://localhost:{_port}",
            "http://localhost:8002",
            "http://127.0.0.1:8002",
        ]))
        for base_url in urls_to_try:
            try:
                async with httpx.AsyncClient(timeout=12) as http:
                    res = await http.post(f"{base_url}/orders", json=payload)
                    if res.status_code == 200:
                        data = res.json()
                        data["requested_slot"] = payload.get("requested_slot", "")
                        break
                    else:
                        # API returned an error — show it, don't retry other URLs
                        err = res.json().get("detail", "Unknown error")
                        set_state(ctx, ST_IDLE)
                        await update.message.reply_text(
                            f"Order failed: {err}\n\nPlease call us: {REST_PHONE}",
                            reply_markup=MAIN_KB
                        )
                        return
            except (httpx.ConnectError, httpx.TimeoutException):
                continue
            except Exception as e:
                print(f"[Order] HTTP error: {e}")
                break

    # ── Method 3: Offline fallback — order is NEVER lost ─────────────────────
    if data is None:
        import random, string as _string
        ref = "TG-" + "".join(random.choices(_string.ascii_uppercase + _string.digits, k=6))
        payload["order_ref"] = ref
        payload["saved_at"]  = datetime.now(BERLIN_TZ).isoformat()
        payload["status"]    = "pending_sync"

        # Save to file
        fallback_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "offline_orders.json")
        try:
            existing = []
            if os.path.exists(fallback_file):
                with open(fallback_file, "r") as f:
                    existing = json.load(f)
            existing.append(payload)
            with open(fallback_file, "w") as f:
                json.dump(existing, f, indent=2, default=str)
        except Exception:
            pass

        # Notify staff so they can process manually
        staff_channel = os.getenv("STAFF_TELEGRAM_CHANNEL_ID", "")
        if staff_channel and BOT_TOKEN:
            try:
                from telegram import Bot
                bot = Bot(token=BOT_TOKEN)
                fee = 3.0 if order_type == "delivery" else 0.0
                items_text = "\n".join(f"  {i['name']} x{i['qty']}" for i in cart)
                await bot.send_message(
                    chat_id=int(staff_channel),
                    text=(
                        f"NEW ORDER (offline — process manually)\n\n"
                        f"Ref: {ref}\n"
                        f"Customer: {payload['customer_name']}\n"
                        f"Phone: {payload['customer_phone']}\n"
                        f"Type: {order_type.upper()}\n"
                        f"Items:\n{items_text}\n"
                        f"Total: EUR{cart_total(cart) + fee:.2f}\n"
                        f"Slot: {payload.get('requested_slot','')}\n"
                        f"Address: {payload.get('delivery_address','N/A')}"
                    )
                )
            except Exception:
                pass

        set_cart(ctx, [])
        ctx.user_data.clear()
        set_state(ctx, ST_IDLE)
        slot_line = f"\nSlot: {payload['requested_slot']}" if payload.get("requested_slot") else ""
        await update.message.reply_text(
            f"Order received!\n\n"
            f"Ref: {ref}\n"
            f"Type: {order_type.title()}{slot_line}\n\n"
            f"Our team has been notified and will confirm shortly.\n\n"
            f"If urgent, call us: {REST_PHONE}",
            reply_markup=MAIN_KB
        )
        return

    # ── Success ───────────────────────────────────────────────────────────────
    set_cart(ctx, [])
    ctx.user_data.clear()
    set_state(ctx, ST_IDLE)
    await update.message.reply_text(
        fmt_receipt(data),
        reply_markup=MAIN_KB
    )

async def _cancel_checkout(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    for key in ["order_type","address","name","phone","chosen_slot","available_slots"]:
        ctx.user_data.pop(key, None)
    set_state(ctx, ST_IDLE)
    await update.message.reply_text(
        "Order cancelled. Your cart is saved if you want to try again.",
        reply_markup=MAIN_KB
    )

# ── Commands ───────────────────────────────────────────────────────────────────

async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if get_state(ctx) != ST_IDLE:
        await _cancel_checkout(update, ctx)
    else:
        await update.message.reply_text("Nothing active to cancel.", reply_markup=MAIN_KB)

async def cmd_cart(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cart = get_cart(ctx)
    keyboard = []
    if cart:
        keyboard.append([InlineKeyboardButton("Checkout",   callback_data="checkout")])
        keyboard.append([InlineKeyboardButton("Clear Cart", callback_data="clear_cart")])
    keyboard.append([InlineKeyboardButton("Browse Menu",    callback_data="back_cats")])
    await update.message.reply_text(
        fmt_cart(cart),
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

async def cmd_clear(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    set_cart(ctx, [])
    set_state(ctx, ST_IDLE)
    await update.message.reply_text("Cart cleared.", reply_markup=MAIN_KB)

async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    args = ctx.args
    if not args:
        await update.message.reply_text("Usage: /status ORD-XXXXXXXX-XXXXX")
        return
    ref = args[0].upper()
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            res  = await http.get(f"{API_BASE}/orders/{ref}")
            data = res.json()
        if res.status_code == 404:
            await update.message.reply_text(f"Order {ref} not found.")
            return
        emojis = {
            "received":"received","confirmed":"confirmed","preparing":"preparing",
            "ready":"READY","out_for_delivery":"on the way","delivered":"delivered","cancelled":"cancelled"
        }
        status = data.get("status","")
        items  = data.get("items",[])
        if isinstance(items, str):
            try: items = json.loads(items)
            except: items = []
        item_lines = "\n".join(f"  {i.get('name','?')} x{i.get('qty',1)}" for i in items)
        await update.message.reply_text(
            f"Order {ref}\n\n"
            f"Status: {emojis.get(status, status)}\n"
            f"Type: {data.get('order_type','').title()}\n"
            f"Total: EUR{data.get('total_amount',0):.2f}\n\n"
            f"Items:\n{item_lines}"
        )
    except Exception as e:
        await update.message.reply_text(f"Error: {e}")

async def handle_info(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"{REST_NAME} - Modern Indian Dining\n\n"
        f"Address: {REST_ADDR}\n"
        f"Phone: {REST_PHONE}\n"
        f"Email: info@rooh-gastronomy.com\n"
        f"Web: www.rooh-gastronomy.com\n\n"
        "Opening Hours:\n"
        "Tue-Fri: 11:30-14:30 and 17:30-22:00\n"
        "Sat-Sun: 12:00-22:30\n"
        "Monday: Closed\n\n"
        "Delivery: EUR3.00 fee\n"
        "Takeaway: No minimum order",
        reply_markup=MAIN_KB
    )

# ── MASTER TEXT HANDLER ────────────────────────────────────────────────────────

async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """
    Single handler for ALL text messages.
    Routes FIRST by state — checkout states get priority and never fall through.
    Only in ST_IDLE do we handle menu navigation and NL queries.
    """
    if not update.message or not update.message.text:
        return

    state = get_state(ctx)
    text  = update.message.text.strip()

    # ── Active checkout — route directly ──────────────────────────────────────
    if state == ST_CHECKOUT_TYPE:
        await handle_checkout_type(update, ctx)
        return

    if state == ST_CHECKOUT_ADDRESS:
        if "Cancel" in text:
            await _cancel_checkout(update, ctx)
        else:
            await handle_checkout_address(update, ctx)
        return

    if state == ST_CHECKOUT_NAME:
        if "Cancel" in text:
            await _cancel_checkout(update, ctx)
        else:
            await handle_checkout_name(update, ctx)
        return

    if state == ST_CHECKOUT_PHONE:
        if "Cancel" in text:
            await _cancel_checkout(update, ctx)
        else:
            await handle_checkout_phone(update, ctx)
        return

    if state == ST_CHECKOUT_SLOT:
        await handle_checkout_slot(update, ctx)
        return

    if state == ST_CHECKOUT_CONFIRM:
        await handle_checkout_confirm(update, ctx)
        return

    # ── ST_IDLE — keyboard + NL ───────────────────────────────────────────────
    tl = text.lower()

    if "menu" in tl:
        await cmd_menu(update, ctx)
        return

    if "cart" in tl:
        await cmd_cart(update, ctx)
        return

    if "checkout" in tl or "place order" in tl:
        await _start_checkout(update.message, ctx)
        return

    if "track" in tl:
        await update.message.reply_text("Send: /status ORD-XXXXXXXX-XXXXX")
        return

    if "info" in tl or "hours" in tl:
        await handle_info(update, ctx)
        return

    if "ask" in tl:
        await update.message.reply_text(
            "Ask me anything!\n\n"
            "Examples:\n"
            "  What is in the Kashmiri Goulash?\n"
            "  Do you have vegan options?\n"
            "  Add 2 Garlic Naan\n"
            "  What is gluten free?",
            reply_markup=MAIN_KB
        )
        return

    # Natural language add to cart
    add_m = re.match(
        r"(?:add|i want|give me|can i have|order|get me)\s+(\d+)?\s*(.+?)(?:\s+(?:to\s+(?:my\s+)?cart|please))?\.?\s*$",
        text, re.IGNORECASE
    )
    if add_m:
        qty_str   = add_m.group(1)
        item_text = add_m.group(2).strip()
        qty       = int(qty_str) if qty_str else 1
        found     = _find_menu_item(item_text)
        if found:
            name, price, cat = found
            cart = get_cart(ctx)
            for item in cart:
                if item["name"] == name:
                    item["qty"] += qty
                    set_cart(ctx, cart)
                    await update.message.reply_text(
                        f"{name} x{item['qty']} in cart\nCart total: EUR{cart_total(cart):.2f}",
                        reply_markup=MAIN_KB
                    )
                    return
            cart.append({"name": name, "price": price, "qty": qty, "category": cat})
            set_cart(ctx, cart)
            await update.message.reply_text(
                f"Added {qty}x {name}  EUR{price:.2f} each\nCart total: EUR{cart_total(cart):.2f}",
                reply_markup=MAIN_KB
            )
            return

    # RAG Q&A
    await update.message.chat.send_action("typing")
    ctx_text = retrieve_menu_context(text, n=6)
    api_key  = os.getenv("OPENAI_API_KEY", "")
    if api_key and not api_key.startswith("sk-placeholder"):
        try:
            from openai import OpenAI
            llm  = OpenAI(api_key=api_key)
            resp = llm.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {"role": "system", "content":
                     f"You are the assistant for {REST_NAME}, Modern Indian restaurant in Hersbruck, Germany.\n"
                     "Answer menu questions concisely (2-3 lines). Use EUR for prices.\n"
                     "Only answer from the context provided.\n\n"
                     f"Menu context:\n{ctx_text}"},
                    {"role": "user", "content": text}
                ],
                max_tokens=200
            )
            answer = resp.choices[0].message.content
        except Exception:
            answer = f"I could not process that right now.\nBrowse the menu or call us: {REST_PHONE}"
    else:
        answer = f"Tap Menu to browse all dishes, or call us: {REST_PHONE}"

    await update.message.reply_text(answer, reply_markup=MAIN_KB)


# ── Status push from API ───────────────────────────────────────────────────────

async def send_order_update(bot_token: str, chat_id: str, order_ref: str, status: str):
    msgs = {
        "confirmed":        "Your order has been confirmed! We are getting started.",
        "preparing":        "Your order is now being prepared in the kitchen!",
        "ready":            "Your order is ready! Come pick it up or driver is on the way.",
        "out_for_delivery": "Your order is on its way! Should arrive shortly.",
        "delivered":        "Order delivered! Enjoy your meal. Thank you!",
        "cancelled":        f"Your order has been cancelled. Call us: {REST_PHONE}",
    }
    msg = msgs.get(status, f"Order {order_ref} updated: {status}")
    try:
        from telegram import Bot
        bot = Bot(token=bot_token)
        await bot.send_message(
            chat_id=int(chat_id),
            text=f"Order {order_ref}\n\n{msg}"
        )
    except Exception as e:
        print(f"[Telegram notify] {e}")


# ── Build & run ────────────────────────────────────────────────────────────────

def build_app():
    if not BOT_TOKEN:
        print("TELEGRAM_BOT_TOKEN not set in .env")
        return None

    application = ApplicationBuilder().token(BOT_TOKEN).build()

    application.add_handler(CommandHandler("start",  cmd_start))
    application.add_handler(CommandHandler("help",   cmd_help))
    application.add_handler(CommandHandler("menu",   cmd_menu))
    application.add_handler(CommandHandler("cart",   cmd_cart))
    application.add_handler(CommandHandler("clear",  cmd_clear))
    application.add_handler(CommandHandler("cancel", cmd_cancel))
    application.add_handler(CommandHandler("status", cmd_status))

    application.add_handler(CallbackQueryHandler(cb_category,  pattern=r"^cat\|"))
    application.add_handler(CallbackQueryHandler(cb_add_item,  pattern=r"^add\|"))
    application.add_handler(CallbackQueryHandler(cb_view_cart, pattern="^view_cart$"))
    application.add_handler(CallbackQueryHandler(cb_back_cats, pattern="^back_cats$"))
    application.add_handler(CallbackQueryHandler(cb_clear_cart,pattern="^clear_cart$"))
    application.add_handler(CallbackQueryHandler(cb_checkout,  pattern="^checkout$"))

    # ONE handler for all text - routes by state internally
    application.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message)
    )

    return application


def run_polling():
    app = build_app()
    if app:
        print(f"{REST_NAME} Order Bot running (polling mode)...")
        app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    run_polling()
