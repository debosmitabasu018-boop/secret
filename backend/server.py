from fastapi import FastAPI, APIRouter, HTTPException
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, Field
from typing import Optional, List
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import os, uuid, re, json, logging

ROOT_DIR = os.path.dirname(__file__)
load_dotenv(os.path.join(ROOT_DIR, ".env"))
client = AsyncIOMotorClient(os.environ["MONGO_URL"])
db = client[os.environ["DB_NAME"]]
app = FastAPI(title="Ledgerly AI API")
api = APIRouter(prefix="/api")
IST = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger("ledgerly")

class Transaction(BaseModel):
    transaction_id: str = Field(default_factory=lambda: f"TX-{uuid.uuid4().hex[:8].upper()}")
    user_id: str = "owner"
    telegram_chat_id: str = "owner-chat"
    transaction_type: str
    category: str
    subcategory: str = ""
    amount: float
    currency: str = "INR"
    payment_method: str = "UNKNOWN"
    description: str
    transaction_date: str
    transaction_time: str
    created_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    source: str = "TELEGRAM"
    original_message: str = ""
    ai_confidence: float = 0.95
    status: str = "CONFIRMED"
    google_sheet_row_id: Optional[str] = None
    google_sync_status: str = "PENDING"
    deletion_status: str = "ACTIVE"

class LoginIn(BaseModel):
    email: str
    password: str

class ParseIn(BaseModel):
    message: str

def now_ist(): return datetime.now(IST)

def classify(text: str):
    lower = text.lower()
    amount_match = re.search(r"(?:₹|rs\.?|inr\s*)?\s*([\d,]+(?:\.\d+)?)", lower)
    amount = float(amount_match.group(1).replace(",", "")) if amount_match else None
    is_expense = any(x in lower for x in ["expense", "spent", "spend", "bought", "paid", "purchase", "cost"])
    is_income = any(x in lower for x in ["received", "income", "sales", "sale", "service worth", "earned", "earning"])
    if is_expense == is_income: is_income = "service" in lower or "sales" in lower
    tx_type = "EXPENSE" if is_expense and not is_income else "INCOME" if is_income else None
    date = (now_ist() - timedelta(days=1)).date().isoformat() if "yesterday" in lower else now_ist().date().isoformat()
    payment = next((x for x in ["UPI", "Cash", "Bank Transfer", "Card", "Credit"] if x.lower() in lower), "UNKNOWN")
    category, sub = ("Transport", "Petrol") if "petrol" in lower or "transport" in lower else ("Materials", "") if "material" in lower else ("Electricity", "") if "electricity" in lower else ("Service", "") if "service" in lower else ("Sales", "") if "sales" in lower else (("Other Expense", "") if tx_type == "EXPENSE" else ("Other Income", ""))
    desc = sub or category
    confidence = 0.97 if amount and tx_type else 0.42
    return {"transaction_type": tx_type, "category": category, "subcategory": sub, "amount": amount, "currency": "INR", "payment_method": payment, "description": desc, "transaction_date": date, "confidence": confidence}

async def gemini_parse(message: str):
    """Use Gemini when configured; deterministic extraction remains a safe local fallback."""
    key = os.environ.get("EMERGENT_LLM_KEY")
    if not key: return classify(message)
    try:
        from emergentintegrations.llm.chat import LlmChat, UserMessage
        prompt = f"Extract bookkeeping transactions from this message as strict JSON array. Each item keys: transaction_type (INCOME or EXPENSE), category, subcategory, amount number, currency INR, payment_method, description, transaction_date (ISO date), confidence number. Never invent missing amount/type/date; use null. Message: {message}"
        chat = LlmChat(api_key=key, session_id=f"parse-{uuid.uuid4().hex}", system_message="You are a precise bookkeeping parser. Return JSON only.").with_model("gemini", "gemini-3-flash-preview")
        response = await chat.send_message(UserMessage(text=prompt))
        raw = response.content if hasattr(response, "content") else str(response)
        parsed = json.loads(raw.replace("```json", "").replace("```", "").strip())
        result = parsed[0] if isinstance(parsed, list) and parsed else {}
        safe = classify(message)
        # Gemini may omit optional values; fill only from deterministic cues, never inventing money.
        result["transaction_type"] = result.get("transaction_type") or safe.get("transaction_type")
        result["amount"] = result.get("amount") if result.get("amount") is not None else safe.get("amount")
        result["transaction_date"] = result.get("transaction_date") or safe.get("transaction_date")
        result["payment_method"] = result.get("payment_method") or safe.get("payment_method") or "UNKNOWN"
        result["currency"] = result.get("currency") or "INR"
        result["confidence"] = float(result.get("confidence") or safe.get("confidence") or 0.35)
        return result
    except Exception as exc:
        logger.warning("Gemini parser fallback: %s", exc)
        return classify(message)

@api.get("/")
async def root(): return {"message": "Ledgerly AI API ready"}

@api.post("/auth/login")
async def login(data: LoginIn):
    if data.email == os.environ.get("OWNER_EMAIL") and data.password == os.environ.get("OWNER_PASSWORD"):
        return {"token": "ledgerly-demo-session", "user": {"name": "Aarav Mehta", "email": data.email}}
    raise HTTPException(401, "Incorrect owner email or password")

@api.post("/transactions/parse")
async def parse_transaction(data: ParseIn):
    return await gemini_parse(data.message)

@api.get("/transactions", response_model=List[Transaction])
async def list_transactions():
    docs = await db.transactions.find({"deletion_status": {"$ne": "DELETED"}}, {"_id": 0}).sort("transaction_date", -1).to_list(500)
    return docs

@api.post("/transactions", response_model=Transaction)
async def create_transaction(tx: Transaction):
    doc = tx.model_dump()
    await db.transactions.insert_one(doc)
    return tx

@api.patch("/transactions/{tx_id}", response_model=Transaction)
async def update_transaction(tx_id: str, tx: Transaction):
    tx.updated_at = datetime.now(timezone.utc).isoformat()
    await db.transactions.replace_one({"transaction_id": tx_id}, tx.model_dump())
    return tx

@api.delete("/transactions/{tx_id}")
async def delete_transaction(tx_id: str):
    await db.transactions.update_one({"transaction_id": tx_id}, {"$set": {"deletion_status": "DELETED", "status": "VOID", "updated_at": datetime.now(timezone.utc).isoformat()}})
    return {"ok": True}

@api.get("/dashboard")
async def dashboard():
    docs = await db.transactions.find({"deletion_status": {"$ne": "DELETED"}}, {"_id": 0}).to_list(1000)
    if not docs:
        docs = await seed_transactions()
    today = now_ist().date().isoformat()
    def total(items, kind): return round(sum(x["amount"] for x in items if x["transaction_type"] == kind), 2)
    todays = [x for x in docs if x["transaction_date"] == today]
    week = [x for x in docs if x["transaction_date"] >= (now_ist().date() - timedelta(days=6)).isoformat()]
    month = [x for x in docs if x["transaction_date"][:7] == today[:7]]
    categories = {}
    for x in docs:
        if x["transaction_type"] == "EXPENSE": categories[x["category"]] = categories.get(x["category"], 0) + x["amount"]
    return {"today": {"income": total(todays,"INCOME"), "expenses": total(todays,"EXPENSE"), "transactions": len(todays)}, "week": {"income": total(week,"INCOME"), "expenses": total(week,"EXPENSE")}, "month": {"income": total(month,"INCOME"), "expenses": total(month,"EXPENSE")}, "category_breakdown": [{"name": k, "value": round(v,2)} for k,v in categories.items()], "daily": daily_chart(docs), "recent": sorted(docs, key=lambda x: x["created_at"], reverse=True)[:6], "sheet_sync": {"status": "DEMO MODE", "synced": len([x for x in docs if x.get("google_sync_status") == "SYNCED"]), "pending": len(docs)}}

def daily_chart(docs):
    out=[]
    for i in range(6,-1,-1):
        d=(now_ist().date()-timedelta(days=i)).isoformat()
        day=[x for x in docs if x["transaction_date"]==d]
        out.append({"day": (now_ist().date()-timedelta(days=i)).strftime("%a"), "income": round(sum(x["amount"] for x in day if x["transaction_type"]=="INCOME"),2), "expenses": round(sum(x["amount"] for x in day if x["transaction_type"]=="EXPENSE"),2)})
    return out

async def seed_transactions():
    base = now_ist().date()
    rows = [
        ("INCOME","Service",8500,"Service retainer","UPI",0), ("EXPENSE","Transport",700,"Petrol & delivery","Cash",0),
        ("EXPENSE","Materials",1250,"Packaging materials","UPI",1), ("INCOME","Sales",4200,"Counter sales","Cash",1),
        ("EXPENSE","Electricity",1800,"Electricity bill","Bank Transfer",2), ("INCOME","Service",6000,"Consulting session","UPI",3),
    ]
    docs=[]
    for kind,cat,amount,desc,pay,days in rows:
        d=(base-timedelta(days=days)).isoformat(); tx=Transaction(transaction_type=kind,category=cat,amount=amount,description=desc,payment_method=pay,transaction_date=d,transaction_time="10:30",original_message=desc,ai_confidence=.98,google_sync_status="SYNCED" if days > 0 else "PENDING")
        docs.append(tx.model_dump())
    await db.transactions.insert_many(docs)
    return docs

@api.get("/sync/status")
async def sync_status(): return {"mode":"DEMO MODE", "status":"Healthy", "last_sync":"Just now", "note":"Writes are safely simulated until Google credentials are connected."}

app.include_router(api)
app.add_middleware(CORSMiddleware, allow_credentials=True, allow_origins=os.environ.get("CORS_ORIGINS", "*").split(","), allow_methods=["*"], allow_headers=["*"])

@app.on_event("shutdown")
async def shutdown(): client.close()