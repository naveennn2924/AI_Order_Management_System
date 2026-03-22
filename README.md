# 🍽️ Rooh Gastronomy — Order Management System

> Unified order platform: WooCommerce website + Telegram bot + phone/walk-in  
> AI-powered menu Q&A · Live dashboard · Deployed on Render free tier

## Architecture

```
WooCommerce Website ──► POST /woocommerce/webhook
                                │
Telegram Bot ─────────► POST /orders          ──► SQLite DB
                                │                      │
Phone / Walk-in ──────► POST /orders (manual)         │
                                │                      ▼
                         FastAPI (Render)    ◄── GET /orders
                                │                      │
                         Dashboard UI ◄────────────────┘
                         /dashboard/ui
```

## Quick Start (Local)

```bash
pip install -r requirements.txt
cp .env.example .env          # fill in your keys

# Start the server (polling mode for Telegram in local dev)
uvicorn main:app --reload --port 8002

# Open dashboard
http://localhost:8002/dashboard/ui

# API docs
http://localhost:8002/docs
```

## Deploy to Render (Free Tier)

```bash
# 1. Push to GitHub
git init && git add . && git commit -m "Rooh Orders v2"
gh repo create rooh-orders --public --push

# 2. Go to render.com → New Web Service → connect your repo
# 3. Render detects render.yaml automatically
# 4. Set environment variables in Render dashboard:
#    OPENAI_API_KEY
#    TELEGRAM_BOT_TOKEN
#    TELEGRAM_WEBHOOK_URL = https://rooh-orders.onrender.com
#    WOOCOMMERCE_WEBHOOK_SECRET
```

## WooCommerce Setup

1. WooCommerce → Settings → Advanced → Webhooks → Add Webhook
2. **Name:** Rooh Order Bot
3. **Status:** Active
4. **Topic:** Order created
5. **Delivery URL:** `https://rooh-orders.onrender.com/woocommerce/webhook`
6. **Secret:** Same value as `WOOCOMMERCE_WEBHOOK_SECRET` in your `.env`
7. Save — WooCommerce will test fire a ping automatically

## Telegram Bot Setup

1. Message @BotFather → `/newbot` → name it "Rooh Order Bot"
2. Copy the token → set `TELEGRAM_BOT_TOKEN` in `.env`
3. **Local dev:** leave `TELEGRAM_WEBHOOK_URL` blank — bot uses polling
4. **Production (Render):** set `TELEGRAM_WEBHOOK_URL=https://rooh-orders.onrender.com`
5. The server auto-registers the webhook on startup

### Staff Channel Notifications
Set `STAFF_TELEGRAM_CHANNEL_ID` to a Telegram channel/group ID.
Every new order (from any source) posts a summary there automatically.

## Telegram Bot Commands (Customer)

```
/start          → Welcome + main menu
/menu           → Browse menu by category
/cart           → View cart
/order          → Checkout (type or takeaway)
/status ORD-... → Track order
/clear          → Clear cart
/help           → Help

Natural language:
"What's in the butter chicken?"
"Add 2 garlic naan to my cart"
"I want lamb biryani and mango lassi"
```

## Menu Upload (RAG)

Upload your menu as a file — the AI learns it and uses it to answer customer questions.

```bash
# Upload a text menu
curl -X POST https://your-app.onrender.com/menu/upload \
  -F "file=@menu.txt"

# Upload a menu image or PDF
curl -X POST https://your-app.onrender.com/menu/upload \
  -F "file=@menu.pdf"

# Ask a menu question
curl -X POST https://your-app.onrender.com/menu/query \
  -H "Content-Type: application/json" \
  -d '{"question": "What vegan dishes do you have?"}'
```

## Key API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/dashboard/ui` | **Live orders dashboard** |
| POST | `/woocommerce/webhook` | WooCommerce order hook |
| POST | `/telegram/webhook` | Telegram webhook (production) |
| POST | `/orders` | Create order (any source) |
| GET | `/orders` | List orders (filter by status/source) |
| PATCH | `/orders/{ref}/status` | Update status → notifies customer |
| GET | `/analytics` | Revenue & order stats |
| POST | `/menu/upload` | Upload menu for AI RAG |
| POST | `/menu/query` | Ask AI about menu |
| GET | `/health` | Render health check |

## Project Files

```
├── main.py           # FastAPI app — all endpoints + dashboard HTML
├── models.py         # SQLAlchemy: Order, TelegramSession, MenuDoc, QueryLog
├── rag.py            # ChromaDB RAG engine for menu Q&A
├── telegram_bot.py   # Full Telegram ordering bot with cart + checkout
├── render.yaml       # Render deployment config
├── requirements.txt
└── .env.example
```

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `OPENAI_API_KEY` | ✅ | GPT-4o-mini for AI + GPT-4o for menu scan |
| `TELEGRAM_BOT_TOKEN` | ✅ | From @BotFather |
| `TELEGRAM_WEBHOOK_URL` | Prod only | Your Render URL |
| `WOOCOMMERCE_WEBHOOK_SECRET` | ✅ | Set in WooCommerce webhooks |
| `STAFF_TELEGRAM_CHANNEL_ID` | Optional | Channel for order notifications |
| `DATABASE_URL` | Optional | Defaults to SQLite |
| `RESTAURANT_NAME` | Optional | Defaults to "Rooh Gastronomy" |
| `RESTAURANT_ADDRESS` | Optional | For bot info message |
