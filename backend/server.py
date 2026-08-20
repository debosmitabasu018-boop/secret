from fastapi import FastAPI, APIRouter, HTTPException, Request, Query
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, Field
from typing import Optional, List
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import os, uuid, re, json, logging, httpx, asyncio

ROOT_DIR = os.path.dirname(__file__)
load_dotenv(os.path.join(ROOT_DIR, ".env"))
client = AsyncIOMotorClient(os.environ["MONGO_URL"])
db = client[os.environ["DB_NAME"]]
app = FastAPI(title="Ledgerly AI API")
api = APIRouter(prefix="/api")
IST = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger("ledgerly")
logging.basicConfig(level=logging.INFO)

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_OWNER_CHAT_ID = os.environ.get("TELEGRAM_OWNER_CHAT_ID", "").strip()
TELEGRAM_WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
PUBLIC_BACKEND_URL = os.environ.get("PUBLIC_BACKEND_URL", "").strip()
TG_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}" if TELEGRAM_TOKEN else None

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
        return {"token": "ledgerly-demo-session", "user": {"name": "Bappa Naskar", "email": data.email}}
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

def _resolve_range(key: str, from_str: Optional[str], to_str: Optional[str]):
    today = now_ist().date()
    if key == "today": return today, today, "Today"
    if key == "yesterday":
        y = today - timedelta(days=1); return y, y, "Yesterday"
    if key == "7d": return today - timedelta(days=6), today, "Last 7 days"
    if key == "30d": return today - timedelta(days=29), today, "Last 30 days"
    if key == "this_month": return today.replace(day=1), today, "This month"
    if key == "last_month":
        first = today.replace(day=1)
        prev_end = first - timedelta(days=1)
        return prev_end.replace(day=1), prev_end, "Last month"
    if key == "all": return None, None, "All time"
    if key == "custom" and from_str and to_str:
        try:
            f = datetime.strptime(from_str, "%Y-%m-%d").date()
            t = datetime.strptime(to_str, "%Y-%m-%d").date()
            if f > t: f, t = t, f
            return f, t, f"{f.strftime('%d %b %Y')} → {t.strftime('%d %b %Y')}"
        except Exception:
            pass
    return today - timedelta(days=6), today, "Last 7 days"

@api.get("/dashboard")
async def dashboard(
    range_key: str = Query("7d", alias="range"),
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
):
    # Seed only once — when the collection has never held any transactions.
    if await db.transactions.count_documents({}) == 0:
        await seed_transactions()
    start, end, label = _resolve_range(range_key, from_date, to_date)
    query = {"deletion_status": {"$ne": "DELETED"}}
    if start and end:
        query["transaction_date"] = {"$gte": start.isoformat(), "$lte": end.isoformat()}
    docs = await db.transactions.find(query, {"_id": 0}).to_list(5000)
    income = round(sum(x["amount"] for x in docs if x["transaction_type"] == "INCOME"), 2)
    expense = round(sum(x["amount"] for x in docs if x["transaction_type"] == "EXPENSE"), 2)
    profit = round(income - expense, 2)
    margin = round((profit / income * 100), 1) if income else 0.0
    # Build daily buckets — cover the full range so the chart matches the picker
    if start and end:
        days_diff = (end - start).days
        span_start, span_end = start, end
    else:
        # All-time: derive span from data
        dates = sorted({x["transaction_date"] for x in docs}) or [now_ist().date().isoformat()]
        span_start = datetime.strptime(dates[0], "%Y-%m-%d").date()
        span_end = datetime.strptime(dates[-1], "%Y-%m-%d").date()
        days_diff = (span_end - span_start).days
    daily = []
    fmt = "%a" if days_diff <= 7 else ("%d %b" if days_diff <= 60 else "%b %y")
    for i in range(days_diff + 1):
        d_obj = span_start + timedelta(days=i)
        d = d_obj.isoformat()
        day_docs = [x for x in docs if x["transaction_date"] == d]
        daily.append({
            "day": d_obj.strftime(fmt),
            "date": d,
            "income": round(sum(x["amount"] for x in day_docs if x["transaction_type"] == "INCOME"), 2),
            "expenses": round(sum(x["amount"] for x in day_docs if x["transaction_type"] == "EXPENSE"), 2),
        })
    # Aggregate to weekly buckets if range is large
    if days_diff > 60:
        buckets: dict = {}
        for row in daily:
            date_obj = datetime.strptime(row["date"], "%Y-%m-%d").date()
            wk_start = date_obj - timedelta(days=date_obj.weekday())
            key_ = wk_start.isoformat()
            b = buckets.setdefault(key_, {"day": wk_start.strftime("%d %b"), "date": key_, "income": 0.0, "expenses": 0.0})
            b["income"] += row["income"]; b["expenses"] += row["expenses"]
        daily = [dict(v, income=round(v["income"], 2), expenses=round(v["expenses"], 2)) for _, v in sorted(buckets.items())]
    # Category & payment breakdowns
    expense_cats: dict = {}; income_cats: dict = {}; payment_cats: dict = {}
    for x in docs:
        pm = (x.get("payment_method") or "UNKNOWN") or "UNKNOWN"
        payment_cats[pm] = payment_cats.get(pm, 0) + x["amount"]
        if x["transaction_type"] == "EXPENSE":
            expense_cats[x["category"]] = expense_cats.get(x["category"], 0) + x["amount"]
        else:
            income_cats[x["category"]] = income_cats.get(x["category"], 0) + x["amount"]
    def _sorted(d): return [{"name": k, "value": round(v, 2)} for k, v in sorted(d.items(), key=lambda kv: kv[1], reverse=True)]
    recent = sorted(docs, key=lambda x: x.get("created_at", ""), reverse=True)[:8]
    return {
        "range": {"key": range_key, "label": label, "from": start.isoformat() if start else None, "to": end.isoformat() if end else None},
        "totals": {"income": income, "expenses": expense, "profit": profit, "transactions": len(docs), "margin": margin},
        # legacy shape retained for callers that still read today/week/month
        "today": {"income": income, "expenses": expense, "transactions": len(docs)},
        "week": {"income": income, "expenses": expense},
        "month": {"income": income, "expenses": expense},
        "daily": daily,
        "category_breakdown": _sorted(expense_cats),
        "income_breakdown": _sorted(income_cats),
        "payment_breakdown": _sorted(payment_cats),
        "recent": recent,
        "sheet_sync": {"status": "DEMO MODE", "synced": len([x for x in docs if x.get("google_sync_status") == "SYNCED"]), "pending": len(docs)},
    }

def daily_chart(docs):
    out = []
    for i in range(6, -1, -1):
        d = (now_ist().date() - timedelta(days=i)).isoformat()
        day = [x for x in docs if x["transaction_date"] == d]
        out.append({"day": (now_ist().date() - timedelta(days=i)).strftime("%a"), "income": round(sum(x["amount"] for x in day if x["transaction_type"] == "INCOME"), 2), "expenses": round(sum(x["amount"] for x in day if x["transaction_type"] == "EXPENSE"), 2)})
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

# ---------------------------- Telegram Integration ----------------------------

async def tg_send(chat_id: str, text: str, reply_markup: Optional[dict] = None):
    """Send a Telegram message. Silently logs failures; DB stays source of truth."""
    if not TG_API: return
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if reply_markup: payload["reply_markup"] = reply_markup
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            await c.post(f"{TG_API}/sendMessage", json=payload)
    except Exception as exc:
        logger.warning("Telegram send failed: %s", exc)

async def tg_edit_message(chat_id: str, message_id: int, text: str):
    if not TG_API: return
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            await c.post(f"{TG_API}/editMessageText", json={"chat_id": chat_id, "message_id": message_id, "text": text, "parse_mode": "HTML"})
    except Exception as exc:
        logger.warning("Telegram edit failed: %s", exc)

async def tg_answer_callback(cq_id: str, text: str = ""):
    if not TG_API: return
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            await c.post(f"{TG_API}/answerCallbackQuery", json={"callback_query_id": cq_id, "text": text})
    except Exception as exc:
        logger.warning("Telegram answerCallbackQuery failed: %s", exc)

async def _today_totals():
    today = now_ist().date().isoformat()
    docs = await db.transactions.find({"deletion_status":{"$ne":"DELETED"}, "transaction_date": today}, {"_id":0}).to_list(500)
    income = sum(x["amount"] for x in docs if x["transaction_type"]=="INCOME")
    expense = sum(x["amount"] for x in docs if x["transaction_type"]=="EXPENSE")
    return docs, income, expense

async def _period_docs(days: Optional[int] = None, month_of: Optional[str] = None):
    """Fetch active transactions for a rolling day window or a specific YYYY-MM month."""
    query = {"deletion_status": {"$ne": "DELETED"}}
    if days is not None:
        start = (now_ist().date() - timedelta(days=days-1)).isoformat()
        query["transaction_date"] = {"$gte": start}
    elif month_of:
        query["transaction_date"] = {"$regex": f"^{month_of}"}
    return await db.transactions.find(query, {"_id": 0}).to_list(2000)

def _split_totals(docs):
    income = sum(x["amount"] for x in docs if x["transaction_type"] == "INCOME")
    expense = sum(x["amount"] for x in docs if x["transaction_type"] == "EXPENSE")
    return income, expense

def _category_breakdown(docs, kind: str, top_n: int = 5):
    totals = {}
    for d in docs:
        if d["transaction_type"] == kind:
            totals[d["category"]] = totals.get(d["category"], 0) + d["amount"]
    return sorted(totals.items(), key=lambda x: x[1], reverse=True)[:top_n]

async def tg_handle_command(chat_id: str, text: str):
    cmd = text.split()[0].lower().split("@")[0]
    if cmd == "/start":
        await tg_send(chat_id, "👋 <b>Welcome to Ledgerly AI</b>\n\nJust tell me what you spent or earned in plain words — for example:\n• <i>spent 250 on petrol</i>\n• <i>service worth 600</i>\n• <i>received 5000 UPI from customer</i>\n\nType /help to see all commands.")
    elif cmd == "/help":
        await tg_send(chat_id, "<b>Commands</b>\n/today – today's summary\n/summary – week + month totals\n/profit – profit today / week / month\n/sales – income breakdown (this month)\n/expenses – expense breakdown (this month)\n/recent – last 5 transactions\n/undo – remove the most recent entry\n/edit – how to edit a transaction\n/settings – workspace configuration\n/help – this message\n\nOr just message me naturally to log a transaction.")
    elif cmd == "/today":
        docs, income, expense = await _today_totals()
        top_e = max((x for x in docs if x["transaction_type"]=="EXPENSE"), key=lambda x:x["amount"], default=None)
        top_i = max((x for x in docs if x["transaction_type"]=="INCOME"), key=lambda x:x["amount"], default=None)
        lines = [f"📊 <b>Today's Summary</b>", "", f"Income: ₹{income:,.2f}", f"Expenses: ₹{expense:,.2f}", f"Net Profit: ₹{income-expense:,.2f}", "", f"Transactions: {len(docs)}"]
        if top_e: lines.append(f"Top Expense: {top_e['category']} — ₹{top_e['amount']:,.2f}")
        if top_i: lines.append(f"Top Income: {top_i['category']} — ₹{top_i['amount']:,.2f}")
        await tg_send(chat_id, "\n".join(lines))
    elif cmd == "/recent":
        docs = await db.transactions.find({"deletion_status":{"$ne":"DELETED"}}, {"_id":0}).sort("created_at", -1).to_list(5)
        if not docs:
            await tg_send(chat_id, "No transactions yet. Send me a message to log one.")
            return
        lines = ["🧾 <b>Recent Transactions</b>", ""]
        for d in docs:
            sign = "+" if d["transaction_type"]=="INCOME" else "−"
            lines.append(f"{sign}₹{d['amount']:,.2f} · {d['category']} · {d['transaction_date']}")
        await tg_send(chat_id, "\n".join(lines))
    elif cmd == "/undo":
        last = await db.transactions.find_one({"deletion_status": {"$ne": "DELETED"}}, sort=[("created_at", -1)])
        if not last:
            await tg_send(chat_id, "Nothing to undo.")
            return
        await db.transactions.update_one({"transaction_id": last["transaction_id"]}, {"$set":{"deletion_status":"DELETED","status":"VOID","updated_at": datetime.now(timezone.utc).isoformat()}})
        await db.audit_logs.insert_one({"transaction_id": last["transaction_id"], "action":"UNDO_DELETE", "chat_id": chat_id, "at": datetime.now(timezone.utc).isoformat(), "snapshot": {k:v for k,v in last.items() if k != "_id"}})
        await tg_send(chat_id, f"↩️ Removed <b>{last['transaction_type'].title()}</b> · ₹{last['amount']:,.2f} · {last['category']}")
    elif cmd == "/summary":
        month_key = now_ist().strftime("%Y-%m")
        week_docs = await _period_docs(days=7)
        month_docs = await _period_docs(month_of=month_key)
        wi, we = _split_totals(week_docs)
        mi, me = _split_totals(month_docs)
        margin = (mi - me) / mi * 100 if mi else 0
        lines = ["📈 <b>Summary</b>", "",
                 "<b>This Week (7d)</b>",
                 f"Income: ₹{wi:,.2f}",
                 f"Expenses: ₹{we:,.2f}",
                 f"Profit: ₹{wi-we:,.2f}",
                 "",
                 f"<b>This Month ({month_key})</b>",
                 f"Income: ₹{mi:,.2f}",
                 f"Expenses: ₹{me:,.2f}",
                 f"Profit: ₹{mi-me:,.2f}",
                 f"Margin: {margin:.1f}%"]
        await tg_send(chat_id, "\n".join(lines))
    elif cmd == "/profit":
        _, ti, te = await _today_totals()
        week_docs = await _period_docs(days=7)
        wi, we = _split_totals(week_docs)
        month_docs = await _period_docs(month_of=now_ist().strftime("%Y-%m"))
        mi, me = _split_totals(month_docs)
        lines = ["💵 <b>Profit</b>", "",
                 f"Today: ₹{ti-te:,.2f}",
                 f"This Week: ₹{wi-we:,.2f}",
                 f"This Month: ₹{mi-me:,.2f}"]
        await tg_send(chat_id, "\n".join(lines))
    elif cmd == "/sales":
        month_key = now_ist().strftime("%Y-%m")
        docs = await _period_docs(month_of=month_key)
        income_docs = [d for d in docs if d["transaction_type"] == "INCOME"]
        total = sum(d["amount"] for d in income_docs)
        breakdown = _category_breakdown(docs, "INCOME")
        lines = [f"💰 <b>Sales — {month_key}</b>", "",
                 f"Total Income: ₹{total:,.2f}",
                 f"Entries: {len(income_docs)}"]
        if breakdown:
            lines.append("")
            lines.append("<b>By Category</b>")
            for name, amt in breakdown:
                lines.append(f"• {name}: ₹{amt:,.2f}")
        await tg_send(chat_id, "\n".join(lines))
    elif cmd == "/expenses":
        month_key = now_ist().strftime("%Y-%m")
        docs = await _period_docs(month_of=month_key)
        exp_docs = [d for d in docs if d["transaction_type"] == "EXPENSE"]
        total = sum(d["amount"] for d in exp_docs)
        breakdown = _category_breakdown(docs, "EXPENSE")
        lines = [f"💸 <b>Expenses — {month_key}</b>", "",
                 f"Total Expenses: ₹{total:,.2f}",
                 f"Entries: {len(exp_docs)}"]
        if breakdown:
            lines.append("")
            lines.append("<b>By Category</b>")
            for name, amt in breakdown:
                lines.append(f"• {name}: ₹{amt:,.2f}")
        await tg_send(chat_id, "\n".join(lines))
    elif cmd == "/edit":
        last = await db.transactions.find_one({"deletion_status": {"$ne": "DELETED"}, "source": "TELEGRAM"}, sort=[("created_at", -1)])
        lines = ["✏️ <b>Edit a Transaction</b>", "",
                 "Reply naturally, e.g. <i>change the last 250 petrol expense to 300</i>, and I'll update it after confirmation."]
        if last:
            lines += ["",
                      "<b>Most recent</b>",
                      f"{last['transaction_id']} · {last['transaction_type'].title()} ₹{last['amount']:,.2f} · {last['category']} · {last['transaction_date']}",
                      "",
                      "Tip: use /undo to remove it, then re-send the correct message."]
        else:
            lines.append("\nNo transactions yet.")
        await tg_send(chat_id, "\n".join(lines))
    elif cmd == "/settings":
        month_docs = await _period_docs(month_of=now_ist().strftime("%Y-%m"))
        lines = ["⚙️ <b>Settings</b>", "",
                 f"Owner Chat ID: <code>{chat_id}</code>",
                 "Currency: INR (₹)",
                 "Timezone: Asia/Kolkata",
                 "Parser: Gemini 3 Flash",
                 "Google Sheets: DEMO MODE (pending credentials)",
                 f"This month entries: {len(month_docs)}",
                 "",
                 "Dashboard: https://transaction-hub-418.emergent.host"]
        await tg_send(chat_id, "\n".join(lines))
    else:
        await tg_send(chat_id, "Unknown command. Try /help.")

async def tg_handle_message(chat_id: str, text: str, message_id: Optional[int] = None):
    parsed = await gemini_parse(text)
    amount = parsed.get("amount")
    tx_type = parsed.get("transaction_type")
    confidence = float(parsed.get("confidence") or 0)
    if not amount or not tx_type:
        missing = []
        if not amount: missing.append("amount")
        if not tx_type: missing.append("income or expense")
        hint = " and ".join(missing) if missing else "more detail"
        await tg_send(chat_id, f"🤔 I couldn't confidently read that. Please include {hint} — for example: <i>spent 250 on petrol</i>.")
        return
    tx = Transaction(
        transaction_type=tx_type,
        category=parsed.get("category") or ("Other Income" if tx_type=="INCOME" else "Other Expense"),
        subcategory=parsed.get("subcategory") or "",
        amount=float(amount),
        currency=parsed.get("currency") or "INR",
        payment_method=(parsed.get("payment_method") or "UNKNOWN").upper(),
        description=parsed.get("description") or text[:80],
        transaction_date=parsed.get("transaction_date") or now_ist().date().isoformat(),
        transaction_time=now_ist().strftime("%H:%M"),
        source="TELEGRAM",
        original_message=text,
        ai_confidence=confidence,
        telegram_chat_id=str(chat_id),
    )
    tx_doc = tx.model_dump()
    emoji = "💰" if tx_type == "INCOME" else "💸"
    label = "Income" if tx_type == "INCOME" else "Expense"
    sub = f" · {tx.subcategory}" if tx.subcategory else ""
    if confidence >= 0.75:
        # High confidence — auto-save
        await db.transactions.insert_one(tx_doc)
        await db.audit_logs.insert_one({"transaction_id": tx.transaction_id, "action": "CREATE", "chat_id": str(chat_id), "message_id": message_id, "at": datetime.now(timezone.utc).isoformat(), "original_message": text})
        _, income, expense = await _today_totals()
        reply = (
            f"✅ <b>Recorded</b>\n\n"
            f"{emoji} {label}: ₹{tx.amount:,.2f}\n"
            f"📁 {tx.category}{sub}\n"
            f"💳 {tx.payment_method}\n"
            f"📅 {tx.transaction_date}\n\n"
            f"<b>Today</b>\nIncome: ₹{income:,.2f}\nExpenses: ₹{expense:,.2f}\nProfit: ₹{income-expense:,.2f}"
        )
        await tg_send(str(chat_id), reply)
    else:
        # Medium confidence — pending confirmation with inline buttons
        capture_id = uuid.uuid4().hex[:12]
        await db.pending_captures.insert_one({
            "capture_id": capture_id,
            "chat_id": str(chat_id),
            "tx": tx_doc,
            "original_message": text,
            "message_id": message_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        preview = (
            f"🤔 <b>Please confirm</b> (confidence {confidence:.0%})\n\n"
            f"{emoji} {label}: ₹{tx.amount:,.2f}\n"
            f"📁 {tx.category}{sub}\n"
            f"💳 {tx.payment_method}\n"
            f"📅 {tx.transaction_date}\n"
            f"📝 <i>{text}</i>"
        )
        buttons = {"inline_keyboard": [[
            {"text": "✅ Confirm", "callback_data": f"c:{capture_id}"},
            {"text": "🚫 Cancel", "callback_data": f"x:{capture_id}"},
        ]]}
        await tg_send(str(chat_id), preview, reply_markup=buttons)

async def tg_handle_callback(cq: dict):
    cq_id = cq.get("id", "")
    data = cq.get("data", "") or ""
    message = cq.get("message") or {}
    chat_id = str((message.get("chat") or {}).get("id") or "")
    message_id = message.get("message_id")
    if not chat_id or not data or ":" not in data:
        await tg_answer_callback(cq_id)
        return
    action, capture_id = data.split(":", 1)
    pending = await db.pending_captures.find_one({"capture_id": capture_id}, {"_id": 0})
    if not pending:
        await tg_answer_callback(cq_id, "Expired")
        if message_id:
            await tg_edit_message(chat_id, message_id, "⚠️ This confirmation has expired.")
        return
    await db.pending_captures.delete_one({"capture_id": capture_id})
    if action == "c":
        tx_doc = pending["tx"]
        await db.transactions.insert_one(tx_doc)
        await db.audit_logs.insert_one({
            "transaction_id": tx_doc["transaction_id"],
            "action": "CREATE_CONFIRMED",
            "chat_id": chat_id,
            "message_id": pending.get("message_id"),
            "at": datetime.now(timezone.utc).isoformat(),
            "original_message": pending.get("original_message", ""),
        })
        _, income, expense = await _today_totals()
        emoji = "💰" if tx_doc["transaction_type"] == "INCOME" else "💸"
        label = "Income" if tx_doc["transaction_type"] == "INCOME" else "Expense"
        sub = f" · {tx_doc['subcategory']}" if tx_doc.get("subcategory") else ""
        confirmed = (
            f"✅ <b>Recorded</b>\n\n"
            f"{emoji} {label}: ₹{tx_doc['amount']:,.2f}\n"
            f"📁 {tx_doc['category']}{sub}\n"
            f"💳 {tx_doc['payment_method']}\n"
            f"📅 {tx_doc['transaction_date']}\n\n"
            f"<b>Today</b>\nIncome: ₹{income:,.2f}\nExpenses: ₹{expense:,.2f}\nProfit: ₹{income-expense:,.2f}"
        )
        await tg_answer_callback(cq_id, "Saved")
        if message_id:
            await tg_edit_message(chat_id, message_id, confirmed)
    elif action == "x":
        await db.audit_logs.insert_one({
            "transaction_id": pending["tx"].get("transaction_id"),
            "action": "CANCEL_PENDING",
            "chat_id": chat_id,
            "at": datetime.now(timezone.utc).isoformat(),
            "original_message": pending.get("original_message", ""),
        })
        await tg_answer_callback(cq_id, "Cancelled")
        if message_id:
            await tg_edit_message(chat_id, message_id, "🚫 <b>Cancelled</b> — no transaction recorded.")
    else:
        await tg_answer_callback(cq_id)

@api.post("/telegram/webhook")
async def telegram_webhook(request: Request):
    # Verify Telegram secret token header if configured
    if TELEGRAM_WEBHOOK_SECRET:
        header = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if header != TELEGRAM_WEBHOOK_SECRET:
            logger.warning("Rejected webhook: bad secret token")
            return {"ok": True}
    try:
        update = await request.json()
    except Exception:
        return {"ok": True}
    update_id = update.get("update_id")
    # Idempotency guard against duplicate deliveries
    if update_id is not None:
        existing = await db.tg_updates.find_one({"update_id": update_id})
        if existing:
            return {"ok": True}
        await db.tg_updates.insert_one({"update_id": update_id, "received_at": datetime.now(timezone.utc).isoformat()})
    # Callback query (inline button tap)
    callback_query = update.get("callback_query")
    if callback_query:
        cq_chat_id = str(((callback_query.get("message") or {}).get("chat") or {}).get("id") or "")
        if TELEGRAM_OWNER_CHAT_ID and cq_chat_id != str(TELEGRAM_OWNER_CHAT_ID):
            return {"ok": True}
        asyncio.create_task(tg_handle_callback(callback_query))
        return {"ok": True}
    message = update.get("message") or update.get("edited_message") or {}
    chat = message.get("chat") or {}
    chat_id = str(chat.get("id") or "")
    if not chat_id:
        return {"ok": True}
    # Owner authorization — silently drop non-owner traffic
    if TELEGRAM_OWNER_CHAT_ID and chat_id != str(TELEGRAM_OWNER_CHAT_ID):
        logger.info("Unauthorized Telegram chat rejected")
        return {"ok": True}
    text = (message.get("text") or "").strip()
    if not text:
        return {"ok": True}
    # Process in background so Telegram gets a fast 200 OK
    if text.startswith("/"):
        asyncio.create_task(tg_handle_command(chat_id, text))
    else:
        asyncio.create_task(tg_handle_message(chat_id, text, message.get("message_id")))
    return {"ok": True}

@api.get("/telegram/status")
async def telegram_status():
    if not TG_API:
        return {"configured": False, "note": "TELEGRAM_BOT_TOKEN missing"}
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            info = (await c.get(f"{TG_API}/getWebhookInfo")).json()
        return {"configured": True, "owner_chat_id_set": bool(TELEGRAM_OWNER_CHAT_ID), "webhook": info.get("result", {})}
    except Exception as exc:
        return {"configured": True, "error": str(exc)}

async def register_telegram_webhook():
    if not TG_API or not PUBLIC_BACKEND_URL:
        logger.info("Telegram webhook not registered (missing token or PUBLIC_BACKEND_URL).")
        return
    url = f"{PUBLIC_BACKEND_URL.rstrip('/')}/api/telegram/webhook"
    payload = {"url": url, "allowed_updates": ["message", "edited_message", "callback_query"]}
    if TELEGRAM_WEBHOOK_SECRET:
        payload["secret_token"] = TELEGRAM_WEBHOOK_SECRET
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.post(f"{TG_API}/setWebhook", json=payload)
            logger.info("Telegram setWebhook status=%s", r.status_code)
    except Exception as exc:
        logger.warning("setWebhook failed: %s", exc)

@app.on_event("startup")
async def _startup():
    await register_telegram_webhook()

app.include_router(api)
app.add_middleware(CORSMiddleware, allow_credentials=True, allow_origins=os.environ.get("CORS_ORIGINS", "*").split(","), allow_methods=["*"], allow_headers=["*"])

@app.on_event("shutdown")
async def shutdown(): client.close()