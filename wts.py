"""
WTS Bot - WhatsApp Task System Wrapper
Local:      python wts.py
Production: Set env vars in Railway, push to GitHub
"""

import asyncio
import json
import os
import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path

import bcrypt
import jwt
import uvicorn
from fastapi import FastAPI, HTTPException, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
from supabase import create_client
from telethon import TelegramClient, events
from telethon.sessions import StringSession

# ─────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────

CONFIG_FILE = "wts_config.json"

def load_config():
    if Path(CONFIG_FILE).exists():
        with open(CONFIG_FILE) as f:
            return json.load(f)
    return {}

def save_config(cfg):
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)
    print(f"✅ Config saved to {CONFIG_FILE}")

def setup_wizard():
    print("\n" + "="*50)
    print("   WTS Bot - First Time Setup")
    print("="*50)
    cfg = {}
    print("\n── Telegram API ──")
    cfg["TG_API_ID"]    = input("Telegram API ID: ").strip()
    cfg["TG_API_HASH"]  = input("Telegram API Hash: ").strip()
    cfg["TG_PHONE"]     = input("Your Telegram phone (e.g. +8801...): ").strip()
    cfg["TG_SESSION"]   = ""
    cfg["BOT_USERNAME"] = input("Bot username (default: @WStaskbot): ").strip() or "@WStaskbot"
    print("\n── Supabase ──")
    cfg["SUPABASE_URL"] = input("Supabase Project URL: ").strip()
    cfg["SUPABASE_KEY"] = input("Supabase Anon Key: ").strip()
    print("\n── Security ──")
    cfg["JWT_SECRET"]   = input("JWT Secret (Enter to auto-generate): ").strip() or secrets.token_hex(32)
    cfg["ADMIN_KEY"]    = input("Admin Key (Enter to auto-generate): ").strip() or secrets.token_hex(16)
    print(f"\n   JWT Secret : {cfg['JWT_SECRET']}")
    print(f"   Admin Key  : {cfg['ADMIN_KEY']}")
    save_config(cfg)
    return cfg

def get_config():
    # Railway env vars take priority
    env = {
        "TG_API_ID":    os.getenv("TG_API_ID"),
        "TG_API_HASH":  os.getenv("TG_API_HASH"),
        "TG_PHONE":     os.getenv("TG_PHONE"),
        "TG_SESSION":   os.getenv("TG_SESSION", ""),
        "BOT_USERNAME": os.getenv("BOT_USERNAME", "@WStaskbot"),
        "SUPABASE_URL": os.getenv("SUPABASE_URL"),
        "SUPABASE_KEY": os.getenv("SUPABASE_KEY"),
        "JWT_SECRET":   os.getenv("JWT_SECRET"),
        "ADMIN_KEY":    os.getenv("ADMIN_KEY"),
    }
    if all([env["TG_API_ID"], env["SUPABASE_URL"], env["JWT_SECRET"]]):
        return env
    cfg = load_config()
    required = ["TG_API_ID", "TG_API_HASH", "TG_PHONE", "SUPABASE_URL", "SUPABASE_KEY", "JWT_SECRET"]
    if not all(k in cfg for k in required):
        cfg = setup_wizard()
    return cfg

# ─────────────────────────────────────────────
# GLOBALS
# ─────────────────────────────────────────────

config       = get_config()
supabase     = create_client(config["SUPABASE_URL"], config["SUPABASE_KEY"])
BOT_USERNAME = config["BOT_USERNAME"]
JWT_SECRET   = config["JWT_SECRET"]
ADMIN_KEY    = config["ADMIN_KEY"]

tg_client = TelegramClient(
    StringSession(config.get("TG_SESSION") or ""),
    int(config["TG_API_ID"]),
    config["TG_API_HASH"]
)

app = FastAPI(title="WTS API")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
security = HTTPBearer()

# ─────────────────────────────────────────────
# JWT
# ─────────────────────────────────────────────

def create_token(user_id: str):
    return jwt.encode(
        {"user_id": user_id, "exp": datetime.utcnow() + timedelta(hours=24)},
        JWT_SECRET, algorithm="HS256"
    )

def verify_token(credentials: HTTPAuthorizationCredentials = Depends(security)):
    try:
        payload = jwt.decode(credentials.credentials, JWT_SECRET, algorithms=["HS256"])
        return payload["user_id"]
    except Exception:
        raise HTTPException(401, "Invalid or expired token")

# ─────────────────────────────────────────────
# DB HELPERS
# ─────────────────────────────────────────────

def db_get_user(username: str):
    r = supabase.table("users").select("*").eq("username", username).execute()
    return r.data[0] if r.data else None

def db_create_user(username: str, password: str):
    hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
    r = supabase.table("users").insert({
        "username": username,
        "password_hash": hashed,
        "balance": 0.0
    }).execute()
    return r.data[0] if r.data else None

def db_get_number(whatsapp_number: str):
    r = supabase.table("numbers").select("*").eq("whatsapp_number", whatsapp_number).execute()
    return r.data[0] if r.data else None

def db_upsert_number(user_id: str, whatsapp_number: str, account_type: str, daily_limit: int):
    existing = db_get_number(whatsapp_number)
    data = {
        "user_id": user_id,
        "account_type": account_type,
        "daily_limit": daily_limit,
        "status": "pending",
        "is_removed": False
    }
    if existing:
        supabase.table("numbers").update(data).eq("whatsapp_number", whatsapp_number).execute()
    else:
        data["whatsapp_number"] = whatsapp_number
        supabase.table("numbers").insert(data).execute()

def db_update_number_status(whatsapp_number: str, status: str, is_removed: bool = False):
    supabase.table("numbers").update({
        "status": status,
        "is_removed": is_removed
    }).eq("whatsapp_number", whatsapp_number).execute()

def db_credit_balance(whatsapp_number: str, earnings: float, raw_message: str):
    row = db_get_number(whatsapp_number)
    if not row:
        print(f"⚠️  Unknown number: {whatsapp_number}")
        return
    user_id   = row["user_id"]
    number_id = row["id"]
    try:
        supabase.table("tasks").insert({
            "number_id":    number_id,
            "user_id":      user_id,
            "earnings_usd": earnings,
            "raw_message":  raw_message,
            "completed_at": datetime.utcnow().isoformat()
        }).execute()
    except Exception as e:
        print(f"⚠️  Duplicate task blocked for {whatsapp_number}: {e}")
        return
    user = supabase.table("users").select("balance").eq("id", user_id).execute()
    if user.data:
        new_balance = round(user.data[0]["balance"] + earnings, 6)
        supabase.table("users").update({"balance": new_balance}).eq("id", user_id).execute()
        print(f"✅ Credited ${earnings} → {whatsapp_number}")

# ─────────────────────────────────────────────
# MESSAGE PARSERS
# ─────────────────────────────────────────────

def parse_task_completion(text: str):
    if "Task Completed" not in text:
        return None
    number   = re.search(r'\b(880\d{9,}|\d{10,13})\b', text)
    earnings = re.search(r'Earnings for this task:\s*(\d+\.\d+)\s*USD', text)
    if number and earnings:
        return number.group(1), float(earnings.group(1))
    return None

def parse_auth_failed(text: str):
    if "Authorization failed" not in text:
        return None
    number = re.search(r'\b(880\d{9,}|\d{10,13})\b', text)
    return number.group(1) if number else None

def parse_login_success(text: str):
    if "logged in successfully" not in text.lower():
        return None
    number = re.search(r'Number:\s*(\d+)', text)
    return number.group(1) if number else None

def parse_pairing_code(text: str):
    match = re.search(r'Pairing code:.*?(\d{4}-\d{4})', text)
    return match.group(1) if match else None

# ─────────────────────────────────────────────
# PASSIVE LISTENER
# ─────────────────────────────────────────────

@tg_client.on(events.NewMessage(from_users=BOT_USERNAME))
async def on_bot_message(event):
    text = event.message.message or ""
    print(f"\n📩 Bot:\n{text[:300]}")
    result = parse_task_completion(text)
    if result:
        number, earnings = result
        db_credit_balance(number, earnings, text)
        return
    number = parse_auth_failed(text)
    if number:
        db_update_number_status(number, status="failed", is_removed=True)
        print(f"🎈 Removed: {number}")

# ─────────────────────────────────────────────
# ADD NUMBER FLOW (SSE)
# ─────────────────────────────────────────────

async def add_number_flow(whatsapp_number: str, account_type: str, limit: str, user_id: str):
    def sse(event: str, data: str):
        return f"event: {event}\ndata: {data}\n\n"
    try:
        bot = await tg_client.get_entity(BOT_USERNAME)
        yield sse("status", "Sending number to bot...")
        await tg_client.send_message(bot, whatsapp_number)
        await asyncio.sleep(4)

        msgs = await tg_client.get_messages(bot, limit=1)
        msg  = msgs[0]
        if not msg.buttons:
            yield sse("error", "Bot did not respond with buttons.")
            return

        yield sse("status", f"Selecting {account_type}...")
        clicked = False
        for row in msg.buttons:
            for btn in row:
                if account_type.lower() in btn.text.lower():
                    await btn.click()
                    clicked = True
                    break
            if clicked:
                break
        if not clicked:
            yield sse("error", f"Could not find '{account_type}' button.")
            return

        await asyncio.sleep(4)
        msgs = await tg_client.get_messages(bot, limit=1)
        msg  = msgs[0]
        if not msg.buttons:
            yield sse("error", "Bot did not respond with limit buttons.")
            return

        yield sse("status", f"Selecting limit {limit}...")
        clicked = False
        for row in msg.buttons:
            for btn in row:
                if btn.text.strip() == str(limit):
                    await btn.click()
                    clicked = True
                    break
            if clicked:
                break
        if not clicked:
            yield sse("error", f"Could not find limit '{limit}'.")
            return

        await asyncio.sleep(4)
        yield sse("status", "Waiting for pairing code...")
        pairing_code = None
        for _ in range(10):
            msgs = await tg_client.get_messages(bot, limit=1)
            code = parse_pairing_code(msgs[0].message or "")
            if code:
                pairing_code = code
                break
            await asyncio.sleep(3)

        if not pairing_code:
            yield sse("error", "Pairing code not received. Try again.")
            return

        db_upsert_number(user_id, whatsapp_number, account_type,
                         int(limit) if limit != "NoLimit" else 999)
        yield sse("pairing_code", pairing_code)
        yield sse("status", "Enter the code in WhatsApp → Linked Devices. Waiting (3 min max)...")

        for _ in range(48):
            msgs = await tg_client.get_messages(bot, limit=1)
            text = msgs[0].message or ""
            success_number = parse_login_success(text)
            if success_number and success_number == whatsapp_number:
                db_update_number_status(whatsapp_number, status="active", is_removed=False)
                yield sse("success", "Account added successfully ✅")
                return
            await asyncio.sleep(5)

        db_update_number_status(whatsapp_number, status="failed")
        yield sse("error", "Timed out. Code expired. Please try again.")

    except Exception as e:
        yield sse("error", f"Error: {str(e)}")

# ─────────────────────────────────────────────
# API ROUTES
# ─────────────────────────────────────────────

class RegisterRequest(BaseModel):
    username: str
    password: str

class LoginRequest(BaseModel):
    username: str
    password: str

class AddNumberRequest(BaseModel):
    whatsapp_number: str
    account_type: str
    limit: str

class AdminResetRequest(BaseModel):
    admin_key: str
    username: str
    new_password: str

@app.get("/")
async def root():
    return {"status": "WTS API running"}

@app.post("/register")
async def register(req: RegisterRequest):
    if not req.username or not req.password:
        raise HTTPException(400, "Username and password required")
    if len(req.password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")
    if db_get_user(req.username):
        raise HTTPException(400, "Username already taken")
    user  = db_create_user(req.username, req.password)
    token = create_token(user["id"])
    return {"token": token, "user_id": user["id"]}

@app.post("/login")
async def login(req: LoginRequest):
    user = db_get_user(req.username)
    if not user or not bcrypt.checkpw(req.password.encode(), user["password_hash"].encode()):
        raise HTTPException(401, "Invalid credentials")
    token = create_token(user["id"])
    return {"token": token, "user_id": user["id"]}

@app.post("/add-number")
async def add_number(req: AddNumberRequest, user_id: str = Depends(verify_token)):
    return StreamingResponse(
        add_number_flow(req.whatsapp_number, req.account_type, req.limit, user_id),
        media_type="text/event-stream"
    )

@app.post("/admin/reset-password")
async def admin_reset(req: AdminResetRequest):
    if req.admin_key != ADMIN_KEY:
        raise HTTPException(403, "Unauthorized")
    hashed = bcrypt.hashpw(req.new_password.encode(), bcrypt.gensalt()).decode()
    supabase.table("users").update({"password_hash": hashed}).eq("username", req.username).execute()
    return {"status": "Password reset successfully"}

@app.get("/health")
async def health():
    return {"status": "ok", "tg": tg_client.is_connected()}

# ─────────────────────────────────────────────
# SESSION GENERATOR (run once locally)
# ─────────────────────────────────────────────

async def generate_session():
    print("\n── Generating Telegram Session String ──")
    client = TelegramClient(StringSession(), int(config["TG_API_ID"]), config["TG_API_HASH"])
    await client.start(phone=config["TG_PHONE"])
    session_string = client.session.save()
    print(f"\n✅ Session string:\n\n{session_string}\n")
    print("→ Add this as TG_SESSION in Railway env vars")
    cfg = load_config()
    cfg["TG_SESSION"] = session_string
    save_config(cfg)
    await client.disconnect()

# ─────────────────────────────────────────────
# KEEP ALIVE (Render free tier anti-sleep)
# ─────────────────────────────────────────────

async def keep_alive():
    import httpx
    await asyncio.sleep(30)  # wait for server to boot first
    render_url = os.getenv("RENDER_URL", "")
    if not render_url:
        print("⚠️  RENDER_URL not set — keep-alive disabled")
        return
    print(f"💓 Keep-alive started → pinging every 10 mins")
    while True:
        await asyncio.sleep(600)
        try:
            async with httpx.AsyncClient() as client:
                r = await client.get(f"{render_url}/health", timeout=10)
                print(f"💓 Ping → {r.status_code}")
        except Exception as e:
            print(f"⚠️  Ping failed: {e}")

# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────

async def main():
    if not config.get("TG_SESSION"):
        await generate_session()
        config["TG_SESSION"] = load_config().get("TG_SESSION", "")

    print("\n🚀 Starting WTS Bot...")
    await tg_client.start(phone=config.get("TG_PHONE"))
    print(f"✅ Telegram connected | Listening to {BOT_USERNAME}")

    port   = int(os.getenv("PORT", 8000))
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=port, log_level="warning"))
    print(f"🌐 API at http://localhost:{port}\n")

    asyncio.create_task(keep_alive())
    await server.serve()

if __name__ == "__main__":
    asyncio.run(main())
