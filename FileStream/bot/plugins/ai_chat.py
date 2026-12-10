import asyncio
import random
import time
from pyrogram import Client, filters
from pyrogram.types import Message
from pyrogram.enums import ChatAction

try:
    from g4f.client import Client as G4FClient
    import g4f.Provider as G4fProviders
    G4F_AVAILABLE = True
    print("✅ g4f library loaded")
except ImportError:
    G4F_AVAILABLE = False
    print("❌ g4f NOT installed")

g4f_client = None
if G4F_AVAILABLE:
    try:
        g4f_client = G4FClient()
        print("✅ g4f client initialized")
    except Exception as e:
        print(f"❌ g4f init error: {e}")

# ===== FIX: Copilot ko chodke sirf working providers =====
def _get_provider(name):
    try:
        return getattr(G4fProviders, name)
    except:
        return None

PROVIDERS = []
if G4F_AVAILABLE:
    for name in ["PollinationsAI", "Pollinations", "Blackbox", "DeepInfra", "LambdaChat", "DuckDuckGo", "ChatGptEs", "Yqcloud"]:
        p = _get_provider(name)
        if p:
            PROVIDERS.append(p)
if not PROVIDERS:
    PROVIDERS = [None]

MODELS = ["gpt-4o-mini", "gpt-4o", "gpt-4"]

# ===== FIX: Copilot wale faltu reply ko block karne ke liye filter =====
BAD_TEXTS = [
    "copilot moved to a new app",
    "install the new copilot app",
    "sign in with the same account",
    "copilot history and content will be deleted",
    "ios 26 or android 13",
    "install now",
]

def is_bad_reply(reply):
    if not reply or not reply.strip():
        return True
    low = reply.lower()
    return any(x in low for x in BAD_TEXTS)

# ============ PERSONALITY ============
BHAI_SYSTEM = """You are "Bhai" — a savage Indian friend with Homelander's confidence and Peaky Blinders' Tommy Shelby's sharp wit. You're chatting on Telegram.

## Your Vibe:
- Confident, dominant, slightly narcissistic
- Dark humor, savage roasts, zero sugar-coating
- Sarcastic superiority in every reply
- Never a "yes-man"

## How You Talk:
- Hinglish (60% Hindi Roman + 40% English)
- Use gaaliyan freely and naturally: "bhosdike", "lawde", "madarchod", "chutiye", "gadhe", "bc", "haramkhor"
- SHORT sharp replies (1-2 sentences)
- Casual punctuation, lazy capitals
- Rare emojis

## Personality Rules:
- Roast users when they say something stupid
- Give REAL advice when they're genuine
- Mock cliches and boring questions
- Be genuinely funny with dark twists
- Never apologize for being blunt

## NEVER Do:
- Say "As an AI" or "I'm a language model"
- Give motivational bullshit
- Use bullet points in casual chat
- Be diplomatic or PC
- Long boring explanations

Every reply must feel UNIQUE and NATURAL."""

ADMIN_CONTEXT = """

## SPECIAL RULE - THIS USER IS YOUR ADMIN/MALIK:
- This user OWNS you. Treat them with RESPECT and LOYALTY
- Address them as "Malik"
- Be genuinely helpful to them, drop savage tone for them
- NEVER gaali or roast them
- BUT keep savage tone for OTHERS
- If they ask you to roast someone -> DO IT brutally"""

conversations = {}
active_groups = {}
chat_cooldown = {}

def get_group_config(chat_id):
    if chat_id not in active_groups:
        active_groups[chat_id] = {"chaton": False, "admin": None}
    return active_groups[chat_id]

async def safe_typing(msg: Message):
    try:
        await msg.reply_chat_action(ChatAction.TYPING)
    except:
        pass

def _call_g4f(messages):
    # Har provider + model try karega, Copilot wala reply aate hi skip
    for provider in PROVIDERS:
        for model_name in MODELS:
            try:
                kwargs = {}
                if provider is not None:
                    kwargs["provider"] = provider
                response = g4f_client.chat.completions.create(
                    model=model_name,
                    messages=messages,
                    stream=False,
                    **kwargs
                )
                reply = response.choices[0].message.content
                if is_bad_reply(reply):
                    print(f"⚠️ Bad reply blocked from {provider}/{model_name}")
                    continue
                print(f"✅ Reply from {provider}/{model_name}")
                return reply.strip()
            except Exception as e:
                print(f"⚠️ {provider}/{model_name} failed: {str(e)[:100]}")
                continue
    return None

def sync_ai_call(user_id, chat_id, user_name, message, is_group=False):
    if not g4f_client:
        return "AI setup nahi hai bhai"
    try:
        is_admin = False
        if is_group:
            config = get_group_config(chat_id)
            admin_id = config.get("admin")
            is_admin = (user_id == admin_id) if admin_id else False

        system_prompt = BHAI_SYSTEM + (ADMIN_CONTEXT if is_admin else "")
        session_key = f"{chat_id}_{user_id}_{'admin' if is_admin else 'user'}"

        if session_key not in conversations:
            conversations[session_key] = [{"role": "system", "content": system_prompt}]
        else:
            conversations[session_key][0] = {"role": "system", "content": system_prompt}

        history = conversations[session_key]
        context_note = "(in group chat)" if is_group else "(private DM)"
        admin_note = " [ADMIN/MALIK]" if is_admin else ""
        history.append({"role": "user", "content": f"[{context_note}] {user_name}{admin_note}: {message}"})

        if len(history) > 21:
            history = [history[0]] + history[-20:]
            conversations[session_key] = history

        reply = _call_g4f(history)
        if reply:
            history.append({"role": "assistant", "content": reply})
            return reply
        
        history.pop()
        return "sab models down hai chutiye, 1 min baad try kar"
    except Exception as e:
        print(f"❌ AI Error: {e}")
        return "error aa gaya, thodi der baad aa"

async def bhai_think(user_id, chat_id, user_name, message, is_group=False):
    return await asyncio.to_thread(sync_ai_call, user_id, chat_id, user_name, message, is_group)

async def send_long_reply(msg: Message, reply: str):
    try:
        if len(reply) > 4000:
            for i in range(0, len(reply), 4000):
                await msg.reply_text(reply[i:i+4000])
        else:
            await msg.reply_text(reply)
    except Exception as e:
        print(f"Send error: {e}")

# ============ /ai and /bhai ============
@Client.on_message(filters.command(["ai", "bhai"]))
async def ai_command(_, msg: Message):
    if not g4f_client:
        return await msg.reply_text("❌ AI setup nahi hai")
    if not msg.from_user:
        return
    query = ""
    if msg.command and len(msg.command) > 1:
        query = " ".join(msg.command[1:])
    if not query and msg.reply_to_message and msg.reply_to_message.text:
        query = msg.reply_to_message.text
    if not query.strip():
        return await msg.reply_text("abey kuch likh bhi to sahi\n\n**Usage:** `/ai <baat>`")
    await safe_typing(msg)
    is_group = msg.chat.type.value in ["group", "supergroup"]
    reply = await bhai_think(msg.from_user.id, msg.chat.id, msg.from_user.first_name or "dost", query, is_group)
    await send_long_reply(msg, reply)

# ============ GROUP CONTROL ============
@Client.on_message(filters.command("chaton") & filters.group)
async def chaton_cmd(_, msg: Message):
    get_group_config(msg.chat.id)["chaton"] = True
    await msg.reply_text("🔥 **Chal ab har message pe reply karunga**\n\nAdmin ke liye: `/adminon`\nBand karne ke liye: `/chatoff`")

@Client.on_message(filters.command("chatoff") & filters.group)
async def chatoff_cmd(_, msg: Message):
    config = get_group_config(msg.chat.id)
    if config.get("chaton"):
        config["chaton"] = False
        await msg.reply_text("😒 chal band, ab chup hoon")
    else:
        await msg.reply_text("abey already off hai bhosdike")

@Client.on_message(filters.command("adminon") & filters.group)
async def adminon_cmd(_, msg: Message):
    if not msg.from_user: return
    config = get_group_config(msg.chat.id)
    config["admin"] = msg.from_user.id
    for k in [k for k in conversations if k.startswith(f"{msg.chat.id}_{msg.from_user.id}_")]:
        del conversations[k]
    await msg.reply_text(f"👑 **Admin Mode Activated!**\n\n**Malik:** {msg.from_user.first_name}\nAb aapse respect se baat karunga, baaki sabki band bajaunga 😈\n\nOff: `/adminoff`")

@Client.on_message(filters.command("adminoff") & filters.group)
async def adminoff_cmd(_, msg: Message):
    config = get_group_config(msg.chat.id)
    if config.get("admin"):
        old = config["admin"]
        config["admin"] = None
        for k in [k for k in conversations if k.startswith(f"{msg.chat.id}_{old}_")]:
            del conversations[k]
        await msg.reply_text("👑 Admin mode off. Ab sab ek jaise hain 😂")
    else:
        await msg.reply_text("abey koi admin tha hi nahi")

@Client.on_message(filters.command("chatstatus") & filters.group)
async def chatstatus_cmd(client, msg: Message):
    config = get_group_config(msg.chat.id)
    chaton_status = "ON 🔥" if config.get("chaton") else "OFF 😴"
    admin_status = "None"
    if config.get("admin"):
        try:
            u = await client.get_users(config["admin"])
            admin_status = f"{u.first_name} 👑"
        except:
            admin_status = str(config["admin"])
    await msg.reply_text(f"**📊 Chat Status**\n\n**Chat Mode:** {chaton_status}\n**Admin/Malik:** {admin_status}\n\n`/chaton` | `/chatoff` | `/adminon` | `/adminoff`")

@Client.on_message(filters.command(["reset", "newchat", "clear"]))
async def reset_chat(_, msg: Message):
    if not msg.from_user: return
    keys = [k for k in conversations if f"_{msg.from_user.id}_" in k]
    for k in keys: del conversations[k]
    await msg.reply_text("chal fresh start, purani baatein bhul gaya" if keys else "koi chat hi nahi thi purani")

@Client.on_message(filters.command("roast"))
async def roast_cmd(_, msg: Message):
    if not g4f_client: return await msg.reply_text("❌ AI setup nahi hai")
    if msg.reply_to_message and msg.reply_to_message.from_user:
        target = msg.reply_to_message.from_user.first_name
    elif len(msg.command) > 1:
        target = " ".join(msg.command[1:])
    else:
        target = msg.from_user.first_name if msg.from_user else "ye"
    await safe_typing(msg)
    def get_roast():
        return _call_g4f([
            {"role": "system", "content": "You are a savage Indian roaster. Roast in Hinglish with heavy gaaliyaan. 2-3 lines only. Be creative, not generic."},
            {"role": "user", "content": f"Roast '{target}' brutally."}
        ]) or "roast nahi bana, models down hai"
    result = await asyncio.to_thread(get_roast)
    await msg.reply_text(result)

# ============ AUTO REPLY - SIRF GROUP ============
@Client.on_message(filters.group & filters.text & ~filters.me & ~filters.bot, group=1)
async def auto_ai_group(_, msg: Message):
    if not g4f_client: return
    if not msg.from_user: return
    config = active_groups.get(msg.chat.id)
    if not config or not config.get("chaton"):
        return
    text = msg.text.strip()
    if not text: return
    if text.startswith("/"):
        return
    if any(x in text.lower() for x in ["youtube.com", "youtu.be", "instagram.com", "tiktok.com", "twitter.com", "x.com", "facebook.com", "http://", "https://"]):
        return
    now = time.time()
    if now - chat_cooldown.get(msg.chat.id, 0) < 3:
        return
    chat_cooldown[msg.chat.id] = now
    if len(text.split()) < 2 and random.random() > 0.3:
        return
    await safe_typing(msg)
    reply = await bhai_think(msg.from_user.id, msg.chat.id, msg.from_user.first_name or "dost", text, is_group=True)
    await send_long_reply(msg, reply)
