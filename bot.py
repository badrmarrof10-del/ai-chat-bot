#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""بوت تليجرام بيرد على أي سؤال بموديل مجاني (Google Gemini).

- مكتبات بايثون القياسية بس (مفيش pip install).
- سيرفر HTTP صغير على $PORT عشان الاستضافة والـ keep-alive.
- long polling في ثريد في الخلفية.

متغيرات البيئة:
  BOT_TOKEN       توكن البوت من BotFather (مطلوب)
  AI_API_KEY      مفتاح Gemini API (مطلوب)
  AI_PROVIDER     gemini أو groq أو pollinations (افتراضي gemini)
  AI_MODEL        الموديل (افتراضي gemini-3.8-flash، أو openai/gpt-oss-120b مع groq)
  PORT            البورت اللي الاستضافة بتديه
  PER_USER_DAILY  أقصى رسايل لكل شخص في اليوم (افتراضي 40)
  GLOBAL_DAILY    أقصى رسايل للبوت كله في اليوم (افتراضي 300)
  MIN_GAP_SEC     أقل فرق بين رسالتين لنفس الشخص (افتراضي 3 ثواني)
  GLOBAL_MIN_GAP_SEC  أقل فرق بين أي رسالتين للبوت كله (افتراضي 0؛ مع Pollinations حط 46)
"""

import json
import os
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
AI_API_KEY = os.environ.get("AI_API_KEY", "").strip()
AI_PROVIDER = os.environ.get("AI_PROVIDER", "gemini").strip().lower()
AI_MODEL = os.environ.get("AI_MODEL", "").strip() or {
    "gemini": "gemini-3.8-flash",
    "groq": "openai/gpt-oss-120b",
    "pollinations": "openai",
}.get(AI_PROVIDER, "gemini-3.8-flash")
_DEFAULT_BASE = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "groq": "https://api.groq.com/openai/v1",
    "pollinations": "https://text.pollinations.ai",
}
AI_BASE = os.environ.get("AI_BASE", "").strip().rstrip("/") or _DEFAULT_BASE.get(AI_PROVIDER, _DEFAULT_BASE["gemini"])
TG_BASE = os.environ.get("TG_BASE", "https://api.telegram.org").rstrip("/")
PORT = int(os.environ.get("PORT", "8080"))
PER_USER_DAILY = int(os.environ.get("PER_USER_DAILY", "40"))
GLOBAL_DAILY = int(os.environ.get("GLOBAL_DAILY", "300"))
MIN_GAP_SEC = float(os.environ.get("MIN_GAP_SEC", "3"))
GLOBAL_MIN_GAP_SEC = float(os.environ.get("GLOBAL_MIN_GAP_SEC", "0"))
MAX_INPUT = int(os.environ.get("MAX_INPUT", "1500"))
HISTORY_TURNS = int(os.environ.get("HISTORY_TURNS", "6"))
MAX_OUTPUT_TOKENS = int(os.environ.get("MAX_OUTPUT_TOKENS", "2048"))
MAX_REPLY_CHARS = 3800

CAIRO = timezone(timedelta(hours=2))

SYSTEM_PROMPT = (
    "انت مساعد ذكي ودود على تليجرام. بترد على أي سؤال.\n"
    "اتكلم بالمصري البسيط لو اللي بيسأل بيكتب عربي، وبإنجليزي لو بيكتب إنجليزي.\n"
    "خلي إجابتك مختصرة وواضحة: من غير مقدمات ولا حشو. لو محتاج تفاصيل، استخدم نقاط قصيرة.\n"
    "لو مش متأكد من حاجة، قول إنك مش متأكد بدل ما تخترع.\n"
    "لو السؤال عن صحة أو قانون أو فلوس بشكل جدي، انصحه يرجع لمتخصص.\n"
    "متقولش أبدًا إنك ChatGPT أو إنك شركة معينة، انت بوت بيساعد الناس."
)

HELP_TEXT = (
    "أهلًا 👋\n"
    "ابعتلي أي سؤال وأنا هرد عليك.\n\n"
    "/reset مسح المحادثة والبدء من جديد\n"
    "/help المساعدة\n\n"
    "ملاحظة: أنا شغال بنسخة مجانية من موديل ذكاء اصطناعي، فيها حد أقصى للاستخدام اليومي، "
    "فلو اليوم زحمة ممكن أقولك جرّب تاني بعدين."
)

bot_id = None
bot_username = None
history = {}
history_lock = threading.Lock()
usage = {}
usage_lock = threading.Lock()


# ---------------------------- Telegram ----------------------------
def tg(method, http_timeout=70, **params):
    url = "%s/bot%s/%s" % (TG_BASE, BOT_TOKEN, method)
    data = json.dumps(params).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=http_timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def tg_quiet(method, **params):
    try:
        return tg(method, http_timeout=30, **params)
    except Exception as e:
        print("[warn] %s failed: %s" % (method, e), flush=True)
        return None


def send_message(chat_id, text, reply_to=None):
    for chunk in split_text(text):
        params = {"chat_id": chat_id, "text": chunk, "disable_web_page_preview": True}
        if reply_to:
            params["reply_to_message_id"] = reply_to
            params["allow_sending_without_reply"] = True
        tg_quiet("sendMessage", **params)


def split_text(text):
    text = (text or "").strip() or "…"
    if len(text) <= MAX_REPLY_CHARS:
        return [text]
    out, buf = [], ""
    for line in text.split("\n"):
        while len(line) > MAX_REPLY_CHARS:
            if buf:
                out.append(buf)
                buf = ""
            out.append(line[:MAX_REPLY_CHARS])
            line = line[MAX_REPLY_CHARS:]
        if len(buf) + len(line) + 1 > MAX_REPLY_CHARS:
            out.append(buf)
            buf = line
        else:
            buf = (buf + "\n" + line) if buf else line
    if buf:
        out.append(buf)
    return out


# ---------------------------- AI ----------------------------
class AIQuota(Exception):
    pass


class AIError(Exception):
    pass


def ai_generate(chat_id, user_text):
    with history_lock:
        turns = list(history.get(chat_id, ()))
    contents = [{"role": role, "parts": [{"text": text}]} for role, text in turns]
    contents.append({"role": "user", "parts": [{"text": user_text}]})
    body = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.85, "topP": 0.95, "maxOutputTokens": MAX_OUTPUT_TOKENS},
    }
    if AI_PROVIDER == "gemini":
        url = "%s/models/%s:generateContent" % (AI_BASE, AI_MODEL)
        headers = {"Content-Type": "application/json", "x-goog-api-key": AI_API_KEY}
        payload = body
    elif AI_PROVIDER == "pollinations":  # مجاني من غير مفتاح (حدود لكل IP)
        url = "%s/openai" % AI_BASE
        headers = {"Content-Type": "application/json"}
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        for role, text in turns:
            messages.append({"role": "assistant" if role == "model" else "user", "content": text})
        messages.append({"role": "user", "content": user_text})
        payload = {"model": AI_MODEL, "messages": messages, "temperature": 0.85,
                   "max_tokens": min(MAX_OUTPUT_TOKENS, 1500)}
    else:  # أي مزود متوافق مع OpenAI (Groq وغيره)
        url = "%s/chat/completions" % AI_BASE
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + AI_API_KEY}
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        for role, text in turns:
            messages.append({"role": "assistant" if role == "model" else "user", "content": text})
        messages.append({"role": "user", "content": user_text})
        payload = {"model": AI_MODEL, "messages": messages,
                   "temperature": 0.85, "top_p": 0.95, "max_tokens": MAX_OUTPUT_TOKENS}
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        if e.code in (429, 402):
            raise AIQuota(detail)
        raise AIError("HTTP %s: %s" % (e.code, detail))
    except Exception as e:
        raise AIError(str(e))

    if AI_PROVIDER != "gemini":
        choices = data.get("choices") or []
        if not choices:
            raise AIError("no choices")
        text = ((choices[0].get("message") or {}).get("content") or "").strip()
        if not text:
            raise AIError("empty text, finishReason=%s" % choices[0].get("finish_reason"))
        return text

    candidates = data.get("candidates") or []
    if not candidates:
        reason = (data.get("promptFeedback") or {}).get("blockReason") or "no candidates"
        raise AIError(reason)
    cand = candidates[0]
    parts = ((cand.get("content") or {}).get("parts") or [])
    text = "".join(p.get("text", "") for p in parts).strip()
    if not text:
        raise AIError("empty text, finishReason=%s" % cand.get("finishReason"))
    return text


# ---------------------------- limits ----------------------------
def today_key():
    return datetime.now(CAIRO).strftime("%Y-%m-%d")


def check_limits(chat_id):
    """يرجع (ok, رسالة_الرفض)."""
    day = today_key()
    now = time.time()
    with usage_lock:
        rec = usage.get(chat_id) or {"day": day, "count": 0, "last": 0.0}
        if rec["day"] != day:
            rec = {"day": day, "count": 0, "last": 0.0}
        total = usage.get("__total__") or {"day": day, "count": 0, "last": 0.0}
        if total["day"] != day:
            total = {"day": day, "count": 0, "last": 0.0}
        if GLOBAL_MIN_GAP_SEC > 0 and now - total.get("last", 0.0) < GLOBAL_MIN_GAP_SEC:
            usage[chat_id] = rec
            usage["__total__"] = total
            wait = int(GLOBAL_MIN_GAP_SEC - (now - total.get("last", 0.0)) + 1)
            return False, "البوت مشغول شوية 🙏 جرّب تاني بعد %d ثانية." % max(1, wait)
        if now - rec["last"] < MIN_GAP_SEC:
            usage[chat_id] = rec
            usage["__total__"] = total
            return False, "استنى %d ثانية بين كل رسالة والتانية 🙏" % max(1, int(MIN_GAP_SEC - (now - rec["last"]) + 1))
        if rec["count"] >= PER_USER_DAILY:
            usage[chat_id] = rec
            usage["__total__"] = total
            return False, "خلصت حصتك من النهاردة (%d رسالة) 😅 تعال تاني بعد نص الليل." % PER_USER_DAILY
        if total["count"] >= GLOBAL_DAILY:
            usage[chat_id] = rec
            usage["__total__"] = total
            return False, "البوت مشغول جدًا النهاردة ووصل للحد المجاني 😅 جرّب تاني بعد نص الليل."
        rec["count"] += 1
        rec["last"] = now
        total["count"] += 1
        total["last"] = now
        usage[chat_id] = rec
        usage["__total__"] = total
    return True, None


def refund_limit(chat_id):
    with usage_lock:
        rec = usage.get(chat_id)
        if rec and rec.get("count", 0) > 0:
            rec["count"] -= 1
        total = usage.get("__total__")
        if total and total.get("count", 0) > 0:
            total["count"] -= 1


# ---------------------------- updates ----------------------------
def add_turn(chat_id, role, text):
    with history_lock:
        buf = history.setdefault(chat_id, deque(maxlen=HISTORY_TURNS * 2))
        buf.append((role, text))


def mentioned(text, entities):
    if not bot_username:
        return False
    handle = "@" + bot_username.lower()
    for ent in entities or []:
        if ent.get("type") == "mention":
            frag = text[ent.get("offset", 0): ent.get("offset", 0) + ent.get("length", 0)]
            if frag.lower() == handle:
                return True
    return handle in text.lower()


def strip_mention(text):
    if not bot_username:
        return text
    for variant in ("@" + bot_username, "@" + bot_username.lower()):
        text = text.replace(variant, " ")
    return " ".join(text.split())


def handle_update(update):
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    chat_type = chat.get("type", "private")
    if chat_id is None:
        return
    text = msg.get("text") or ""
    msg_id = msg.get("message_id")
    entities = msg.get("entities") or []
    is_private = chat_type == "private"

    if not text:
        if is_private:
            send_message(chat_id, "أنا بفهم النصوص بس لحد دلوقتي 🙏 اكتبلي سؤالك.")
        return

    # أوامر
    if text.startswith("/"):
        cmd = text.split()[0].split("@")[0].lower()
        if cmd == "/start":
            send_message(chat_id, HELP_TEXT)
            return
        if cmd == "/help":
            send_message(chat_id, HELP_TEXT)
            return
        if cmd == "/reset":
            with history_lock:
                history.pop(chat_id, None)
            send_message(chat_id, "مسحت المحادثة ✅ ابدأ من جديد.")
            return
        if not is_private:
            return

    # في الجروبات: نرد بس لو حد نادى علينا أو رد على رسالة البوت
    if not is_private:
        reply_to = msg.get("reply_to_message") or {}
        replied_to_bot = (reply_to.get("from") or {}).get("id") == bot_id
        if not (replied_to_bot or mentioned(text, entities)):
            return
        text = strip_mention(text)

    text = text.strip()
    if not text:
        return
    if len(text) > MAX_INPUT:
        send_message(chat_id, "رسالتك طويلة أوي 🙏 اختصرها شوية (%d حرف كحد أقصى)." % MAX_INPUT, msg_id)
        return

    ok, why = check_limits(chat_id)
    if not ok:
        send_message(chat_id, why, msg_id)
        return

    tg_quiet("sendChatAction", chat_id=chat_id, action="typing")
    try:
        answer = ai_generate(chat_id, text)
    except AIQuota:
        refund_limit(chat_id)
        print("[info] AI quota hit for chat %s" % chat_id, flush=True)
        send_message(chat_id, "وصلنا للحد المجاني بتاع الموديل النهاردة 😅 جرّب تاني بعد نص الليل.", msg_id)
        return
    except AIError as e:
        refund_limit(chat_id)
        print("[error] AI failed for chat %s: %s" % (chat_id, e), flush=True)
        send_message(chat_id, "معلش، حصلت مشكلة عندي دلوقتي. جرّب تبعت تاني بعد شوية 🙏", msg_id)
        return

    send_message(chat_id, answer, msg_id)
    add_turn(chat_id, "user", text)
    add_turn(chat_id, "model", answer)
    print("[info] replied to chat %s (%d chars in, %d out)" % (chat_id, len(text), len(answer)), flush=True)


def poll_forever():
    global bot_id, bot_username
    try:
        me = tg("getMe", http_timeout=30)
        info = me.get("result") or {}
        bot_id = info.get("id")
        bot_username = info.get("username")
        print("[info] bot online: @%s" % bot_username, flush=True)
    except Exception as e:
        print("[warn] getMe failed (will retry in loop): %s" % e, flush=True)

    offset = None
    while True:
        try:
            params = {"timeout": 50, "allowed_updates": ["message", "edited_message"]}
            if offset is not None:
                params["offset"] = offset
            resp = tg("getUpdates", http_timeout=70, **params)
            for update in resp.get("result") or []:
                offset = (update.get("update_id") or 0) + 1
                try:
                    handle_update(update)
                except Exception as e:
                    print("[error] update failed: %s" % e, flush=True)
        except Exception as e:
            print("[warn] polling error: %s" % e, flush=True)
            time.sleep(3)


# ---------------------------- web server ----------------------------
class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"ok"
        self.send_response(200 if self.path in ("/", "/healthz", "/health") else 404)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.path in ("/", "/healthz", "/health"):
            self.wfile.write(body)

    do_HEAD = do_GET

    def log_message(self, *args):
        pass


def self_ping_forever():
    """نبض داخلي: بنبعت طلب على رابط الخدمة كل 10 دقايق عشان Render مايعتبرهايش ساكنة.
    Render بيحدد الرابط في RENDER_EXTERNAL_URL. لو مش موجود (تشغيل محلي) مبنعملش حاجة."""
    base = os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    if not base:
        return
    url = base + "/healthz"
    while True:
        time.sleep(600)
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                print("[info] self-ping %s" % r.status, flush=True)
        except Exception as e:
            print("[warn] self-ping failed: %s" % e, flush=True)


def main():
    if not BOT_TOKEN:
        print("[error] BOT_TOKEN مش موجود. ضيفه في Environment Variables.", flush=True)
    if not AI_API_KEY and AI_PROVIDER != "pollinations":
        print("[error] AI_API_KEY مش موجود. ضيفه في Environment Variables.", flush=True)

    threading.Thread(target=self_ping_forever, daemon=True).start()
    if BOT_TOKEN:
        threading.Thread(target=poll_forever, daemon=True).start()
    else:
        print("[error] البوت مش هيشتغل من غير BOT_TOKEN.", flush=True)

    server = ThreadingHTTPServer(("0.0.0.0", PORT), Health)
    print("[info] health server on port %s" % PORT, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
