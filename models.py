from sqlalchemy import create_engine, Column, Integer, String, Float, DateTime, Text, Boolean
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from datetime import datetime
import os
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./rooh_orders.db")
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class Order(Base):
    __tablename__ = "orders"

    id               = Column(Integer, primary_key=True, index=True)
    order_ref        = Column(String, unique=True, index=True)
    source           = Column(String, nullable=False)   # woocommerce | telegram | phone | walkin
    customer_name    = Column(String, nullable=False)
    customer_phone   = Column(String, nullable=True)
    customer_email   = Column(String, nullable=True)
    order_type       = Column(String, nullable=False)   # delivery | takeaway | dine_in
    items            = Column(Text, nullable=False)     # JSON
    subtotal         = Column(Float, nullable=False, default=0.0)
    delivery_fee     = Column(Float, nullable=False, default=0.0)
    total_amount     = Column(Float, nullable=False, default=0.0)
    delivery_address = Column(Text, nullable=True)
    status           = Column(String, default="received")
    # received → confirmed → preparing → ready → out_for_delivery → delivered | cancelled
    kitchen_notes    = Column(Text, nullable=True)
    ai_priority      = Column(String, nullable=True)    # normal | high | urgent
    allergen_flags   = Column(Text, nullable=True)      # JSON list
    payment_method   = Column(String, nullable=True)
    payment_status   = Column(String, nullable=True)
    woo_order_id     = Column(String, nullable=True)    # original WooCommerce ID
    telegram_chat_id = Column(String, nullable=True)   # for sending status updates
    created_at       = Column(DateTime, default=datetime.utcnow)
    updated_at       = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    estimated_ready  = Column(DateTime, nullable=True)
    estimated_delivery = Column(DateTime, nullable=True)


class TelegramSession(Base):
    """Tracks multi-step order conversations in Telegram."""
    __tablename__ = "telegram_sessions"

    id          = Column(Integer, primary_key=True)
    chat_id     = Column(String, unique=True, index=True)
    username    = Column(String, nullable=True)
    state       = Column(String, default="idle")
    # idle | browsing | ordering | confirming | awaiting_address | awaiting_name | awaiting_phone
    cart        = Column(Text, default="[]")            # JSON list of cart items
    order_type  = Column(String, nullable=True)
    address     = Column(Text, nullable=True)
    name        = Column(String, nullable=True)
    phone       = Column(String, nullable=True)
    created_at  = Column(DateTime, default=datetime.utcnow)
    updated_at  = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class MenuDoc(Base):
    """Stores uploaded menu documents for RAG retrieval."""
    __tablename__ = "menu_docs"

    id          = Column(Integer, primary_key=True)
    filename    = Column(String, nullable=False)
    content     = Column(Text, nullable=False)       # raw extracted text
    ingested    = Column(Boolean, default=False)     # added to ChromaDB vector store
    uploaded_at = Column(DateTime, default=datetime.utcnow)


class QueryLog(Base):
    __tablename__ = "query_logs"
    id         = Column(Integer, primary_key=True)
    question   = Column(Text)
    answer     = Column(Text)
    source     = Column(String, default="api")  # api | telegram
    created_at = Column(DateTime, default=datetime.utcnow)


def create_tables():
    Base.metadata.create_all(bind=engine)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
