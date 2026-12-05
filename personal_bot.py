import os
import re
import io
import csv
import json
import time
import hmac
import hashlib
import secrets
import logging
import psycopg2
from psycopg2.extras import RealDictCursor
from psycopg2.pool import ThreadedConnectionPool
from flask import Flask, request, render_template_string, redirect, url_for, session, jsonify, Response
from flask_cors import CORS
import telebot
from telebot import types
import anthropic
import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - omnibot_saas - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------
# [أمان] إخفاء التوكنات ومفاتيح API من أي سطر في اللوج
# ---------------------------------------------------------------
_TELEGRAM_TOKEN_RE = re.compile(r"\d{6,12}:[A-Za-z0-9_-]{30,}")
_ANTHROPIC_KEY_RE = re.compile(r"sk-ant-[A-Za-z0-9_\-]+")


def mask_secrets(value):
    text = str(value)
    text = _TELEGRAM_TOKEN_RE.sub("[TOKEN]", text)
    text = _ANTHROPIC_KEY_RE.sub("[API_KEY]", text)
    return text


class SecretMaskFilter(logging.Filter):
    def filter(self, record):
        try:
            record.msg = mask_secrets(record.getMessage())
            record.args = ()
        except Exception:
            pass
        return True


for _handler in logging.getLogger().handlers:
    _handler.addFilter(SecretMaskFilter())

app = Flask(__name__)
CORS(app)
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)

DATABASE_URL = os.environ.get("DATABASE_URL")
ADMIN_SECRET = os.environ.get("ADMIN_SECRET")
ADMIN_CHAT_ID = os.environ.get("ADMIN_CHAT_ID", "").strip()
UNLIMITED_CHAT_IDS = [
    cid.strip() for cid in os.environ.get("UNLIMITED_CHAT_IDS", "").split(",") if cid.strip()
]
if ADMIN_CHAT_ID and ADMIN_CHAT_ID not in UNLIMITED_CHAT_IDS:
    UNLIMITED_CHAT_IDS.append(ADMIN_CHAT_ID)

ALERT_BOT_TOKEN = os.environ.get("ALERT_BOT_TOKEN", "").strip()
DEFAULT_ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY")
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-haiku-4-5-20251001")
META_VERIFY_TOKEN = os.environ.get("META_VERIFY_TOKEN", "ousama_verify_2026")
META_APP_SECRET = os.environ.get("META_APP_SECRET", "").strip()
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").strip()

# [أمان] مفتاح توقيع روابط المعاينة: ثابت بين إعادات التشغيل إن ضبطت FLASK_SECRET_KEY على Railway
DEMO_SIGNING_KEY = str(os.environ.get("FLASK_SECRET_KEY") or ADMIN_SECRET or app.secret_key)

app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
if os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("FORCE_HTTPS", "1") == "1":
    app.config["SESSION_COOKIE_SECURE"] = True

app.config["ADMIN_SESSION_COOKIE_NAME"] = "omnibot_admin_session"
app.config["CLIENT_SESSION_COOKIE_NAME"] = "omnibot_client_session"


@app.before_request
def isolate_session_cookie_by_route():
    if request.path.startswith("/client"):
        app.session_cookie_name = app.config["CLIENT_SESSION_COOKIE_NAME"]
    else:
        app.session_cookie_name = app.config["ADMIN_SESSION_COOKIE_NAME"]


@app.after_request
def apply_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response


_failed_admin_attempts = {}
_webchat_hits = {}

ADMIN_MAX_FAILS = 5
ADMIN_LOCK_SECONDS = 300
WEBCHAT_MAX_PER_MIN = 20


def get_client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def is_admin_ip_blocked(ip):
    now = time.time()
    attempts = [t for t in _failed_admin_attempts.get(ip, []) if now - t < ADMIN_LOCK_SECONDS]
    _failed_admin_attempts[ip] = attempts
    return len(attempts) >= ADMIN_MAX_FAILS


def record_failed_admin_attempt(ip):
    now = time.time()
    attempts = [t for t in _failed_admin_attempts.get(ip, []) if now - t < ADMIN_LOCK_SECONDS]
    attempts.append(now)
    _failed_admin_attempts[ip] = attempts


def clear_failed_admin_attempts(ip):
    _failed_admin_attempts.pop(ip, None)


def is_webchat_rate_limited(key):
    now = time.time()
    hits = [t for t in _webchat_hits.get(key, []) if now - t < 60]
    if len(hits) >= WEBCHAT_MAX_PER_MIN:
        _webchat_hits[key] = hits
        return True
    hits.append(now)
    _webchat_hits[key] = hits
    return False


def safe_compare_secret(provided_secret, expected_secret):
    if not provided_secret or not expected_secret:
        return False
    try:
        return hmac.compare_digest(
            str(provided_secret).encode("utf-8"),
            str(expected_secret).encode("utf-8")
        )
    except Exception:
        return False


def verify_meta_signature(raw_body_bytes, signature_header):
    if not META_APP_SECRET:
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected_sig = hmac.new(
        META_APP_SECRET.encode("utf-8"),
        raw_body_bytes,
        hashlib.sha256
    ).hexdigest()
    received_sig = signature_header.split("=", 1)[1].strip()
    return hmac.compare_digest(expected_sig, received_sig)


DEMO_QUESTION_LIMIT = int(os.environ.get("DEMO_QUESTION_LIMIT", "10"))
DEMO_LIMIT_MESSAGE = os.environ.get(
    "DEMO_LIMIT_MESSAGE",
    "✨ لقد أتممت 10 رسائل في هذه الجلسة التجريبية، وأتمنى أن تكون لمست كيف يعمل المساعد الذكي.\n"
    "إذا كنت ترغب في تجربة إضافية أو بناء بوت متكامل ومخصص بالكامل لنشاطك التجاري، يسعدني جداً تواصلك المباشر عبر زر (📞 تواصل مع موظف) لنبدأ تجهيز نسختك الخاصة."
)

# [تعديل] هذه القواعد تُضاف فقط للبوتات التي لا يحتوي برومبتها على كتلة [LEAD_READY].
# بوت الأحذية وبوت OmniBot Pro الجديدان فيهما الكتلة، فلا تُضاف إليهما ولا تتجاوز برومبتهما.
DEFAULT_LEAD_RULES = """

[تعليمات العمل واستخراج المتطلبات - إلزامية]:
1. قدّم نفسك باحترافية ولباقة، واسأل العميل عما يريده لمشروعه.
2. اجعل ردودك مختصرة وواضحة ومفيدة، واسأل سؤالاً أو سؤالين في كل رسالة لجمع جميع البيانات التالية لصناعة البوت الخاص به:
   - اسم العميل أو اسم مشروعه/شركته.
   - وسيلة التواصل (رقم الهاتف أو الواتساب أو معرف تيليجرام).
   - نوع النشاط التجاري (متجر، مطعم، عيادة، خدمات، إلخ).
   - المنصة المطلوبة للبوت (تيليجرام، واتساب، إنستجرام، موقع إلكتروني).
   - المهام والتعليمات المطلوبة من البوت بالتفصيل (الرد على الأسئلة، عرض الأسعار، استقبال الطلبات، حجز المواعيد، إلخ).
   - أسلوب أو لهجة البوت المفضلة (رسمي، ودي، فصحى، لهجة محلية).
3. لا ترسل الكتلة البرمجية التالية إلا عندما تكتمل لديك جميع البيانات الستة السابقة من العميل:
[LEAD_READY]
• الاسم / المشروع: ...
• وسيلة التواصل: ...
• نوع النشاط: ...
• المنصة المطلوبة: ...
• المهام والتعليمات المطلوبة: ...
• أسلوب البوت: ...
[/LEAD_READY]
4. لا تذكر للعميل وجود هذه العلامات البرمجية، ولا تكرر إرسال [LEAD_READY] إذا تم جمع البيانات بالفعل.
"""

db_pool = None
if DATABASE_URL:
    try:
        db_pool = ThreadedConnectionPool(minconn=1, maxconn=20, dsn=DATABASE_URL)
        logger.info("ThreadedConnectionPool initialized successfully.")
    except Exception as e:
        logger.error(f"Failed to create Connection Pool: {e}")


def get_db_connection():
    if db_pool:
        return db_pool.getconn()
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured.")
    return psycopg2.connect(DATABASE_URL)


def release_db_connection(conn):
    if db_pool and conn:
        try:
            db_pool.putconn(conn)
        except Exception as e:
            logger.error(f"Error returning connection to pool: {e}")
    elif conn:
        try:
            conn.close()
        except Exception:
            pass


def init_db():
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS clients (
                bot_token TEXT PRIMARY KEY,
                client_name TEXT NOT NULL,
                system_prompt TEXT NOT NULL,
                welcome_message TEXT,
                notify_chat_id TEXT,
                auto_replies TEXT DEFAULT '{}',
                quick_buttons TEXT DEFAULT '[]',
                anthropic_key TEXT,
                platform TEXT DEFAULT 'telegram',
                extra_token TEXT,
                is_active BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS platform TEXT DEFAULT 'telegram';")
        cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS extra_token TEXT;")
        cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS welcome_message TEXT;")
        cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS notify_chat_id TEXT;")
        cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS auto_replies TEXT DEFAULT '{}';")
        cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS quick_buttons TEXT DEFAULT '[]';")
        # [جديد] مفتاح عرض عشوائي لكل بوت يُستعمل في رابط المعاينة بدل التوكن
        cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS demo_key TEXT;")
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_clients_demo_key ON clients (demo_key);")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS chat_history (
                id SERIAL PRIMARY KEY,
                bot_token TEXT,
                chat_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("ALTER TABLE chat_history ADD COLUMN IF NOT EXISTS bot_token TEXT;")
        cur.execute("ALTER TABLE chat_history ALTER COLUMN chat_id TYPE TEXT USING chat_id::TEXT;")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS leads (
                id SERIAL PRIMARY KEY,
                bot_token TEXT NOT NULL,
                client_name TEXT NOT NULL,
                platform TEXT NOT NULL,
                sender_chat_id TEXT NOT NULL,
                sender_label TEXT,
                message_text TEXT NOT NULL,
                is_read BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cur.execute("ALTER TABLE leads ADD COLUMN IF NOT EXISTS is_read BOOLEAN DEFAULT FALSE;")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS client_portal_tokens (
                id SERIAL PRIMARY KEY,
                bot_token TEXT NOT NULL,
                access_token TEXT UNIQUE NOT NULL,
                is_active BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # [جديد] توليد demo_key للبوتات الموجودة التي لا تملك واحداً
        cur.execute("SELECT bot_token FROM clients WHERE demo_key IS NULL")
        for (existing_token,) in cur.fetchall():
            cur.execute(
                "UPDATE clients SET demo_key = %s WHERE bot_token = %s",
                (secrets.token_urlsafe(24), existing_token)
            )

        conn.commit()
        cur.close()
        logger.info("Database schema ready.")
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error(f"Database init error: {e}")
    finally:
        release_db_connection(conn)


init_db()


def save_message(bot_id, chat_id, role, content):
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO chat_history (bot_token, chat_id, role, content) VALUES (%s, %s, %s, %s)",
            (str(bot_id), str(chat_id), str(role), str(content))
        )
        conn.commit()
        cur.close()
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error(f"Error saving message: {e}")
    finally:
        release_db_connection(conn)


def count_user_questions(bot_id, chat_id):
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT COUNT(*) AS cnt FROM chat_history WHERE bot_token = %s AND chat_id = %s AND role = 'user'",
            (str(bot_id), str(chat_id))
        )
        row = cur.fetchone()
        cur.close()
        return int(row["cnt"]) if row else 0
    except Exception as e:
        logger.error(f"Error counting user questions: {e}")
        return 0
    finally:
        release_db_connection(conn)


def get_chat_history(bot_id, chat_id, limit=14):
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("""
            SELECT role, content FROM (
                SELECT id, role, content FROM chat_history
                WHERE bot_token = %s AND chat_id = %s
                ORDER BY id DESC LIMIT %s
            ) sub ORDER BY id ASC
        """, (str(bot_id), str(chat_id), int(limit)))
        rows = cur.fetchall()
        cur.close()
        return [{"role": r["role"], "content": r["content"]} for r in rows]
    except Exception as e:
        logger.error(f"Error getting chat history: {e}")
        return []
    finally:
        release_db_connection(conn)


def clear_user_context_keep_quota(bot_id, chat_id):
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM chat_history WHERE bot_token = %s AND chat_id = %s AND role = 'assistant'",
            (str(bot_id), str(chat_id))
        )
        conn.commit()
        cur.close()
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error(f"Error resetting assistant context: {e}")
    finally:
        release_db_connection(conn)


def get_client(bot_id):
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT * FROM clients WHERE bot_token = %s", (str(bot_id),))
        client = cur.fetchone()
        cur.close()
        return client
    except Exception as e:
        logger.error(f"Error fetching client: {e}")
        return None
    finally:
        release_db_connection(conn)


def get_client_by_demo_key(demo_key):
    if not demo_key:
        return None
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT * FROM clients WHERE demo_key = %s", (str(demo_key).strip(),))
        client = cur.fetchone()
        cur.close()
        return client
    except Exception as e:
        logger.error(f"Error fetching client by demo key: {e}")
        return None
    finally:
        release_db_connection(conn)


def ensure_demo_key(bot_token):
    """يعيد مفتاح العرض العشوائي للبوت، وينشئه إن لم يكن موجوداً."""
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT demo_key FROM clients WHERE bot_token = %s", (str(bot_token),))
        row = cur.fetchone()
        if not row:
            cur.close()
            return None
        if row[0]:
            cur.close()
            return row[0]
        new_key = secrets.token_urlsafe(24)
        cur.execute("UPDATE clients SET demo_key = %s WHERE bot_token = %s", (new_key, str(bot_token)))
        conn.commit()
        cur.close()
        return new_key
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error(f"Error ensuring demo key: {e}")
        return None
    finally:
        release_db_connection(conn)


def has_lead_already_submitted(bot_token, sender_chat_id, message_text):
    """[تعديل] يمنع التكرار بنفس النص فقط، فيمكن للزبون نفسه تقديم طلب جديد مختلف."""
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT COUNT(*) AS cnt FROM leads WHERE bot_token = %s AND sender_chat_id = %s AND message_text = %s",
            (str(bot_token), str(sender_chat_id), str(message_text))
        )
        row = cur.fetchone()
        cur.close()
        return (int(row["cnt"]) > 0) if row else False
    except Exception as e:
        logger.error(f"Error checking existing lead: {e}")
        return False
    finally:
        release_db_connection(conn)


def save_lead(bot_token, client_name, platform, sender_chat_id, sender_label, message_text):
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO leads (bot_token, client_name, platform, sender_chat_id, sender_label, message_text, is_read)
            VALUES (%s, %s, %s, %s, %s, %s, FALSE)
        """, (
            str(bot_token),
            str(client_name),
            str(platform),
            str(sender_chat_id),
            str(sender_label),
            str(message_text)
        ))
        conn.commit()
        cur.close()
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error(f"Error saving lead: {e}")
    finally:
        release_db_connection(conn)


def issue_client_portal_token(bot_token):
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "UPDATE client_portal_tokens SET is_active = FALSE WHERE bot_token = %s AND is_active = TRUE",
            (str(bot_token),)
        )
        new_token = secrets.token_urlsafe(24)
        cur.execute(
            "INSERT INTO client_portal_tokens (bot_token, access_token, is_active) VALUES (%s, %s, TRUE)",
            (str(bot_token), new_token)
        )
        conn.commit()
        cur.close()
        return new_token
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error(f"Error issuing client portal token: {e}")
        return None
    finally:
        release_db_connection(conn)


def get_active_client_portal_tokens_map():
    conn = None
    mapping = {}
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT bot_token, access_token FROM client_portal_tokens WHERE is_active = TRUE ORDER BY id DESC")
        for row in cur.fetchall():
            bt = str(row["bot_token"])
            if bt not in mapping:
                mapping[bt] = row["access_token"]
        cur.close()
    except Exception as e:
        logger.error(f"Error loading portal tokens map: {e}")
    finally:
        release_db_connection(conn)
    return mapping


def validate_portal_access_token(access_token):
    if not access_token:
        return None
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("""
            SELECT t.bot_token, c.client_name, c.platform, c.is_active AS bot_active
            FROM client_portal_tokens t
            JOIN clients c ON c.bot_token = t.bot_token
            WHERE t.access_token = %s AND t.is_active = TRUE
        """, (str(access_token).strip(),))
        row = cur.fetchone()
        cur.close()
        return dict(row) if row else None
    except Exception as e:
        logger.error(f"Error validating portal token: {e}")
        return None
    finally:
        release_db_connection(conn)


def clear_admin_session_keys():
    for k in ("admin_auth", "is_admin"):
        session.pop(k, None)
    if session.get("session_owner") == "admin":
        session.pop("session_owner", None)


def clear_client_session_keys():
    for k in ("client_auth", "client_bot_token"):
        session.pop(k, None)
    if session.get("session_owner") == "client":
        session.pop("session_owner", None)


def is_admin_authorized():
    if not ADMIN_SECRET:
        return False
    if session.get("session_owner") == "admin" and session.get("admin_auth") is True:
        return True
    req_secret = request.args.get("secret", "") or request.headers.get("X-Admin-Secret", "")
    if safe_compare_secret(req_secret, ADMIN_SECRET):
        clear_client_session_keys()
        session["session_owner"] = "admin"
        session["admin_auth"] = True
        return True
    return False


def get_authorized_client_bot_token():
    if session.get("session_owner") != "client" or session.get("client_auth") is not True:
        return None
    bt = session.get("client_bot_token")
    return str(bt).strip() if bt else None


# ---------------------------------------------------------------
# [إصلاح أمني] رابط المعاينة: لا يحمل التوكن أبداً
# الشكل الجديد: /client/demo/<demo_key>/<sender_chat_id>/<sig>
# demo_key = مفتاح عشوائي مخزن في قاعدة البيانات (ليس توكن البوت)
# sig = توقيع يربط الرابط بزبون واحد، ويُحسب بمفتاح سري من الخادم
# ---------------------------------------------------------------
def generate_demo_user_token(demo_key, sender_chat_id):
    payload = f"{str(demo_key).strip()}:{str(sender_chat_id).strip()}".encode("utf-8")
    secret = DEMO_SIGNING_KEY.encode("utf-8")
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()[:24]


def verify_demo_user_token(demo_key, sender_chat_id, provided_sig):
    if not demo_key or not sender_chat_id or not provided_sig:
        return False
    expected = generate_demo_user_token(demo_key, sender_chat_id)
    return hmac.compare_digest(expected.encode("utf-8"), str(provided_sig).strip().encode("utf-8"))


def build_demo_user_portal_url(host_url, bot_token, sender_chat_id):
    clean_host = (host_url or "").rstrip("/").replace("http://", "https://")
    if not clean_host:
        return ""
    demo_key = ensure_demo_key(bot_token)
    if not demo_key:
        return ""
    sig = generate_demo_user_token(demo_key, sender_chat_id)
    return f"{clean_host}/client/demo/{demo_key}/{sender_chat_id}/{sig}"


def send_to_chat_id(bot_token, target_chat_id, text):
    if not bot_token or not target_chat_id:
        return False
    try:
        bot = telebot.TeleBot(str(bot_token).strip())
        bot.send_message(str(target_chat_id).strip(), str(text))
        return True
    except Exception as e:
        logger.error(f"Error sending to chat_id ({target_chat_id}): {mask_secrets(e)}")
        return False


def resolve_target_chat_id(client_data):
    client_chat = (client_data.get("notify_chat_id") or "").strip()
    return client_chat or ADMIN_CHAT_ID


def notify_telegram_target(client_data, platform, sender_id, sender_label, user_text, is_urgent=False):
    target_chat_id = resolve_target_chat_id(client_data)
    if not target_chat_id:
        return False

    alert_token = ALERT_BOT_TOKEN if ALERT_BOT_TOKEN else (
        client_data["bot_token"] if platform == "telegram" else ""
    )
    if not alert_token:
        return False

    badge = "✅ تم استخراج بيانات عميل كاملة" if is_urgent else "🔔 إشعار جديد"
    msg = (
        f"{badge} ({str(platform).upper()})\n"
        f"• المصدر: {client_data['client_name']}\n"
        f"• حساب المرسل: {sender_label}\n"
        f"• المعرف: {sender_id}\n"
        f"-------------------------\n"
        f"{user_text}"
    )
    return send_to_chat_id(alert_token, target_chat_id, msg)


def handle_incoming_notification(client_data, platform, sender_id, sender_label, user_text, is_urgent=False):
    save_lead(client_data["bot_token"], client_data["client_name"], platform, sender_id, sender_label, user_text)
    notify_telegram_target(client_data, platform, sender_id, sender_label, user_text, is_urgent=is_urgent)


def build_telegram_keyboard(client_data):
    raw_btns = client_data.get("quick_buttons") or "[]"
    try:
        btn_list = json.loads(raw_btns) if isinstance(raw_btns, str) else raw_btns
    except Exception:
        btn_list = []

    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    if isinstance(btn_list, list) and len(btn_list) > 0:
        buttons = [types.KeyboardButton(str(b).strip()) for b in btn_list if str(b).strip()]
        if buttons:
            markup.add(*buttons)
    markup.add(
        types.KeyboardButton("👁️ لوحتي التجريبية"),
        types.KeyboardButton("📞 تواصل مع موظف"),
        types.KeyboardButton("🔄 محادثة جديدة")
    )
    return markup


def match_auto_reply(client_data, user_text):
    raw_rules = client_data.get("auto_replies") or "{}"
    try:
        rules = json.loads(raw_rules) if isinstance(raw_rules, str) else raw_rules
        if not isinstance(rules, dict):
            return None
        lower_text = user_text.strip().lower()
        for keyword, reply in rules.items():
            kw = str(keyword).strip().lower()
            if kw and kw in lower_text:
                return str(reply)
    except Exception:
        pass
    return None


def clean_telegram_text(text):
    """[جديد] يزيل رموز الماركداون (** و ## و ---) التي يمنعها البرومبت لكن يكتبها النموذج أحياناً."""
    if not text:
        return text
    cleaned = text.replace("**", "")
    cleaned = re.sub(r"^\s{0,3}#{1,6}\s*", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"^\s*-{3,}\s*$", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def extract_and_notify_lead(client_data, platform, sender_id, sender_label, ai_reply_text):
    pattern = r"\[LEAD_READY\](.*?)\[/LEAD_READY\]"
    match = re.search(pattern, ai_reply_text, flags=re.DOTALL)
    if not match:
        return ai_reply_text.strip(), False

    extracted_data = match.group(1).strip()
    clean_reply_for_user = re.sub(pattern, "", ai_reply_text, flags=re.DOTALL).strip()
    created = False

    if extracted_data:
        # [تعديل] عنوان عام بدل "طلب صناعة بوت"، لأنه يناسب بوتات المتاجر أيضاً
        formatted_report = f"📋 طلب جديد:\n{extracted_data}"
        if not has_lead_already_submitted(client_data["bot_token"], sender_id, formatted_report):
            handle_incoming_notification(
                client_data,
                platform,
                sender_id,
                sender_label,
                formatted_report,
                is_urgent=True
            )
            created = True

    return clean_reply_for_user, created


def generate_ai_reply(client_data, chat_id, user_text, platform="telegram", sender_label="عميل", base_url=""):
    bot_id = client_data["bot_token"]
    is_admin_user = str(chat_id).strip() in UNLIMITED_CHAT_IDS

    if DEMO_QUESTION_LIMIT > 0 and not is_admin_user:
        used_questions = count_user_questions(bot_id, chat_id)
        if used_questions >= DEMO_QUESTION_LIMIT:
            return DEMO_LIMIT_MESSAGE

    save_message(bot_id, chat_id, "user", user_text)
    used_now = count_user_questions(bot_id, chat_id)
    remaining = 999 if is_admin_user else max(0, DEMO_QUESTION_LIMIT - used_now)

    auto_msg = match_auto_reply(client_data, user_text)
    if auto_msg:
        save_message(bot_id, chat_id, "assistant", auto_msg)
        return auto_msg

    history = get_chat_history(bot_id, chat_id, limit=14)
    api_key = (client_data.get("anthropic_key") or "").strip() or DEFAULT_ANTHROPIC_KEY
    if not api_key:
        return "عذراً، الخدمة قيد التهيئة حالياً."

    # [تعديل] ملاحظة الحصة محايدة، ولا تأمر البوت بجمع "متطلبات مشروع" فتتجاوز برومبت المتجر
    if is_admin_user:
        quota_note = "(معلومة للبوت: هذه جلسة عرض غير محدودة. لا تذكر هذه المعلومة للعميل.)"
    else:
        quota_note = (
            f"(معلومة للبوت: هذه نسخة تجريبية ولدى العميل {remaining} رسائل متبقية. "
            f"كن مفيداً ومختصراً، ولا تذكر هذه المعلومة للعميل.)"
        )

    system_prompt_text = client_data["system_prompt"]
    prompt_parts = [system_prompt_text]
    # [تعديل] القواعد الافتراضية تُضاف فقط إن لم يكن في البرومبت كتلة [LEAD_READY] خاصة به
    if "[LEAD_READY]" not in system_prompt_text:
        prompt_parts.append(DEFAULT_LEAD_RULES)
    prompt_parts.append(quota_note)
    full_system_prompt = "\n".join(prompt_parts)

    try:
        ai_client = anthropic.Anthropic(api_key=api_key)
        response = ai_client.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=700,
            system=full_system_prompt,
            messages=history
        )
        raw_reply = clean_telegram_text(response.content[0].text)
        clean_reply, lead_created = extract_and_notify_lead(client_data, platform, chat_id, sender_label, raw_reply)

        effective_base = (base_url or PUBLIC_BASE_URL).strip()
        if lead_created and effective_base and platform == "telegram":
            demo_url = build_demo_user_portal_url(effective_base, bot_id, chat_id)
            if demo_url:
                clean_reply += f"\n\n👁️ يمكنك معاينة طلبك في لوحتك الخاصة من هنا:\n{demo_url}"

        save_message(bot_id, chat_id, "assistant", clean_reply)

        if DEMO_QUESTION_LIMIT > 0 and remaining == 0 and not is_admin_user:
            clean_reply += "\n\n✨ (أنهيت رسائلك التجريبية الـ 10؛ اضغط على «📞 تواصل مع موظف» لإطلاق بوتك الخاص!)"

        return clean_reply
    except Exception as e:
        logger.error(f"AI Error ({client_data['client_name']}): {mask_secrets(e)}")
        return "عذراً، حدث خطأ تقني مؤقت. يرجى المحاولة مرة أخرى."


def set_tg_webhook(bot_token, host_url):
    webhook_url = f"{host_url}/webhook/{bot_token}"
    res = requests.get(
        f"https://api.telegram.org/bot{bot_token}/setWebhook",
        params={"url": webhook_url},
        timeout=10
    )
    return res.json()

@app.route("/", methods=["GET"])
def index():
    return "OmniBot SaaS Platform is Online!", 200


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if not ADMIN_SECRET:
        return "يرجى ضبط متغير البيئة ADMIN_SECRET أولاً في Railway.", 500

    client_ip = get_client_ip()
    if is_admin_ip_blocked(client_ip):
        return "تم حظر المحاولات مؤقتاً بسبب تكرار رمز الدخول الخاطئ. يرجى المحاولة بعد 5 دقائق.", 429

    error = ""
    if request.method == "POST":
        entered_secret = request.form.get("secret", "").strip()
        if safe_compare_secret(entered_secret, ADMIN_SECRET):
            clear_failed_admin_attempts(client_ip)
            clear_client_session_keys()
            session["session_owner"] = "admin"
            session["admin_auth"] = True
            return redirect(url_for("admin_dashboard"))
        record_failed_admin_attempt(client_ip)
        error = "رمز الدخول غير صحيح."

    return f"""
    <!DOCTYPE html><html lang="ar" dir="rtl"><head><meta charset="UTF-8"><title>دخول الإدارة</title>
    <style>body{{font-family:system-ui;background:#0b1120;color:#f8fafc;display:flex;justify-content:center;align-items:center;height:100vh;margin:0}}
    .box{{background:#1e293b;padding:28px;border-radius:12px;width:340px;border:1px solid #334155}}
    input{{width:100%;padding:10px;margin:12px 0;border-radius:8px;border:1px solid #334155;background:#0f172a;color:#fff;box-sizing:border-box}}
    button{{width:100%;padding:10px;border:none;border-radius:8px;background:#0284c7;color:#fff;font-weight:bold;cursor:pointer}}
    .err{{color:#f87171;font-size:13px;margin-bottom:8px}}</style></head>
    <body><form method="POST" class="box"><h2>🔐 دخول لوحة الإدارة</h2>
    {"<div class='err'>" + error + "</div>" if error else ""}
    <input type="password" name="secret" placeholder="أدخل ADMIN_SECRET" required>
    <button type="submit">دخول</button></form></body></html>
    """


@app.route("/admin/logout", methods=["GET"])
def admin_logout():
    clear_admin_session_keys()
    return redirect(url_for("admin_login"))


@app.route("/admin/notifications-status", methods=["GET"])
def admin_notifications_status():
    if not is_admin_authorized():
        return jsonify({"error": "unauthorized"}), 403
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT COUNT(*) AS cnt FROM leads WHERE is_read = FALSE")
        row_u = cur.fetchone()
        unread_count = row_u["cnt"] if row_u else 0

        cur.execute("SELECT client_name, platform, message_text, created_at FROM leads ORDER BY id DESC LIMIT 1")
        latest = cur.fetchone()
        cur.close()
        return jsonify({
            "unread_count": unread_count,
            "latest": dict(latest) if latest else None
        })
    except Exception as e:
        logger.error(f"Error fetching notification status: {e}")
        return jsonify({"unread_count": 0, "latest": None})
    finally:
        release_db_connection(conn)


@app.route("/admin/mark-read", methods=["POST"])
def admin_mark_read():
    if not is_admin_authorized():
        return "غير مصرح", 403
    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("UPDATE leads SET is_read = TRUE WHERE is_read = FALSE")
        conn.commit()
        cur.close()
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error(f"Error marking leads read: {e}")
    finally:
        release_db_connection(conn)
    return redirect(url_for("admin_dashboard", msg="تم تحديد جميع الطلبات كمقروءة."))


@app.route("/admin/test-alert", methods=["POST"])
def admin_test_alert():
    if not is_admin_authorized():
        return "غير مصرح", 403

    sample_report = (
        "📋 طلب صناعة بوت كامل (تجريبي):\n"
        "• الاسم / المشروع: اختبار النظام\n"
        "• وسيلة التواصل: لوحة الأدمن\n"
        "• نوع النشاط: تجربة الإشعارات\n"
        "• المنصة المطلوبة: Telegram\n"
        "• المهام والتعليمات المطلوبة: التأكد من وصول التقرير النهائي فقط."
    )
    save_lead(
        "system_test",
        "اختبار المنصة",
        "admin_test",
        ADMIN_CHAT_ID or "admin",
        "لوحة التحكم",
        sample_report
    )

    sent_tg = False
    if ALERT_BOT_TOKEN and ADMIN_CHAT_ID:
        sent_tg = send_to_chat_id(ALERT_BOT_TOKEN, ADMIN_CHAT_ID, sample_report)

    if sent_tg:
        msg = "✅ تم إرسال التقرير التجريبي إلى صفحة الأدمن وإلى تيليجرام بنجاح!"
    else:
        msg = "⚠️ تم تسجيل الإشعار في صفحة الأدمن؛ تحقق من ضبط ALERT_BOT_TOKEN وADMIN_CHAT_ID لإرسال تيليجرام."

    return redirect(url_for("admin_dashboard", msg=msg))


@app.route("/admin/export-leads", methods=["GET"])
def admin_export_leads():
    if not is_admin_authorized():
        return "غير مصرح", 403

    conn = None
    rows = []
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT id, client_name, platform, sender_chat_id, sender_label, message_text, is_read, created_at FROM leads ORDER BY id DESC")
        rows = cur.fetchall()
        cur.close()
    except Exception as e:
        logger.error(f"Export error: {e}")
    finally:
        release_db_connection(conn)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["ID", "Client", "Platform", "Sender ID", "Sender Label", "Message", "Is Read", "Created At"])
    for r in rows:
        writer.writerow([
            r["id"], r["client_name"], r["platform"], r["sender_chat_id"],
            r["sender_label"], r["message_text"], r["is_read"], r["created_at"]
        ])

    return Response(
        output.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=omnibot_extracted_leads.csv"}
    )


@app.route("/admin/issue-client-portal", methods=["POST"])
def admin_issue_client_portal():
    if not is_admin_authorized():
        return "غير مصرح", 403
    bot_token = request.form.get("token", "").strip()
    if not bot_token or not get_client(bot_token):
        return redirect(url_for("admin_dashboard", msg="⚠️ تعذر العثور على البوت لتوليد رابط العميل."))

    access_tok = issue_client_portal_token(bot_token)
    if not access_tok:
        return redirect(url_for("admin_dashboard", msg="❌ فشل إنشاء رمز دخول للعميل."))

    host_url = (PUBLIC_BASE_URL or request.host_url).rstrip("/").replace("http://", "https://")
    portal_url = f"{host_url}/client/login/{access_tok}"
    return redirect(url_for("admin_dashboard", msg="✅ تم إصدار رابط دخول خاص ومستقل للعميل.", portal_url=portal_url))


@app.route("/admin/clear-chats", methods=["POST"])
def admin_clear_chats():
    if not is_admin_authorized():
        return "غير مصرح", 403
    token = request.form.get("token", "").strip()
    if not token:
        return redirect(url_for("admin_dashboard", msg="⚠️ يرجى تحديد البوت لتصفير محادثاته."))

    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("DELETE FROM chat_history WHERE bot_token = %s", (token,))
        conn.commit()
        cur.close()
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error(f"Clear chats error: {e}")
    finally:
        release_db_connection(conn)

    return redirect(url_for("admin_dashboard", msg="🔄 تم تصفير جميع رسائل المحادثات لهذا البوت بنجاح."))


@app.route("/admin/clear-leads", methods=["POST"])
def admin_clear_leads():
    if not is_admin_authorized():
        return "غير مصرح", 403
    token = request.form.get("token", "").strip()
    if not token:
        return redirect(url_for("admin_dashboard", msg="⚠️ يرجى تحديد البوت لمسح إشعاراته."))

    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("DELETE FROM leads WHERE bot_token = %s", (token,))
        conn.commit()
        cur.close()
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error(f"Clear leads error: {e}")
    finally:
        release_db_connection(conn)

    return redirect(url_for("admin_dashboard", msg="🧹 تم مسح إشعارات هذا البوت بنجاح."))


@app.route("/admin", methods=["GET", "POST"])
def admin_dashboard():
    if not is_admin_authorized():
        return redirect(url_for("admin_login"))

    msg = request.args.get("msg", "")
    client_portal_url = request.args.get("portal_url", "")

    if request.method == "POST":
        platform = request.form.get("platform", "telegram").strip()
        token = request.form.get("token", "").strip()
        name = request.form.get("name", "عميل جديد").strip()
        prompt = request.form.get("prompt", "أنت مساعد ذكي.").strip()
        welcome_message = request.form.get("welcome_message", "").strip()
        notify_chat_id = request.form.get("notify_chat_id", "").strip()
        auto_replies_raw = request.form.get("auto_replies", "{}").strip() or "{}"
        quick_buttons_raw = request.form.get("quick_buttons", "[]").strip() or "[]"
        extra_token = request.form.get("extra_token", "").strip()
        api_key = request.form.get("api_key", "").strip() or DEFAULT_ANTHROPIC_KEY

        try:
            parsed_auto = json.loads(auto_replies_raw)
            if not isinstance(parsed_auto, dict):
                raise ValueError("auto_replies must be dict")
            auto_replies_json = json.dumps(parsed_auto, ensure_ascii=False)
        except Exception:
            auto_replies_json = "{}"
            msg = "⚠️ تنبيه: تم ضبط الردود التلقائية على {} بسبب صيغة JSON غير صالحة."

        try:
            parsed_btns = json.loads(quick_buttons_raw)
            if not isinstance(parsed_btns, list):
                raise ValueError("quick_buttons must be list")
            quick_buttons_json = json.dumps(parsed_btns, ensure_ascii=False)
        except Exception:
            quick_buttons_json = "[]"

        if token:
            conn = None
            try:
                conn = get_db_connection()
                cur = conn.cursor()
                cur.execute("""
                    INSERT INTO clients (
                        bot_token, client_name, system_prompt, welcome_message,
                        notify_chat_id, auto_replies, quick_buttons, anthropic_key,
                        platform, extra_token, is_active, demo_key
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE, %s)
                    ON CONFLICT (bot_token) DO UPDATE SET
                        client_name = EXCLUDED.client_name,
                        system_prompt = EXCLUDED.system_prompt,
                        welcome_message = EXCLUDED.welcome_message,
                        notify_chat_id = EXCLUDED.notify_chat_id,
                        auto_replies = EXCLUDED.auto_replies,
                        quick_buttons = EXCLUDED.quick_buttons,
                        anthropic_key = EXCLUDED.anthropic_key,
                        platform = EXCLUDED.platform,
                        extra_token = EXCLUDED.extra_token,
                        is_active = TRUE
                """, (
                    token, name, prompt, welcome_message, notify_chat_id,
                    auto_replies_json, quick_buttons_json, api_key, platform, extra_token,
                    secrets.token_urlsafe(24)
                ))
                conn.commit()
                cur.close()

                host_url = (PUBLIC_BASE_URL or request.host_url).rstrip("/").replace("http://", "https://")
                if platform == "telegram":
                    tg_res = set_tg_webhook(token, host_url)
                    if tg_res.get("ok"):
                        msg = f"✅ تم حفظ وتفعيل بوت تيليجرام ({name}) وضبط Webhook بنجاح!"
                    else:
                        msg = f"⚠️ تم الحفظ، ملاحظة تيليجرام: {tg_res.get('description')}"
                elif platform == "whatsapp":
                    msg = f"✅ تم تفعيل بوت واتساب ({name}). رابط Webhook: {host_url}/webhook/whatsapp"
                elif platform == "instagram":
                    msg = f"✅ تم تفعيل بوت إنستجرام ({name}). رابط Webhook: {host_url}/webhook/instagram"
                elif platform == "web":
                    msg = f"✅ تم تفعيل بوت الموقع ({name}). رابط API: {host_url}/api/webchat/{token}"
            except Exception as e:
                if conn:
                    conn.rollback()
                logger.error(f"Save client error: {e}")
                msg = "❌ حدث خطأ أثناء الحفظ. يرجى التحقق من المدخلات."
            finally:
                release_db_connection(conn)

    conn = None
    clients = []
    leads = []
    unread_count = 0
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("SELECT * FROM clients ORDER BY created_at DESC")
        clients = cur.fetchall()

        cur.execute("SELECT * FROM leads ORDER BY id DESC LIMIT 60")
        leads = cur.fetchall()

        cur.execute("SELECT COUNT(*) AS cnt FROM leads WHERE is_read = FALSE")
        r_unread = cur.fetchone()
        unread_count = r_unread["cnt"] if r_unread else 0
        cur.close()
    except Exception as e:
        logger.error(f"Dashboard load error: {e}")
    finally:
        release_db_connection(conn)

    active_count = sum(1 for c in clients if c.get("is_active"))
    portal_tokens_map = get_active_client_portal_tokens_map()

    return render_template_string(
        DASHBOARD_HTML,
        clients=clients,
        leads=leads,
        active_count=active_count,
        unread_count=unread_count,
        demo_limit=DEMO_QUESTION_LIMIT,
        portal_tokens_map=portal_tokens_map,
        client_portal_url=client_portal_url,
        msg=msg
    )


@app.route("/admin/toggle", methods=["POST"])
def admin_toggle():
    if not is_admin_authorized():
        return "غير مصرح", 403
    token = request.form.get("token", "").strip()
    state = request.form.get("active", "true").lower() == "true"

    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("UPDATE clients SET is_active = %s WHERE bot_token = %s", (state, token))
        conn.commit()
        cur.close()
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error(f"Toggle error: {e}")
    finally:
        release_db_connection(conn)

    action_word = "تفعيل" if state else "إيقاف"
    return redirect(url_for("admin_dashboard", msg=f"تم {action_word} البوت بنجاح."))


@app.route("/admin/rehook", methods=["POST"])
def admin_rehook():
    if not is_admin_authorized():
        return "غير مصرح", 403
    token = request.form.get("token", "").strip()
    host_url = (PUBLIC_BASE_URL or request.host_url).rstrip("/").replace("http://", "https://")
    tg_res = set_tg_webhook(token, host_url)
    if tg_res.get("ok"):
        return redirect(url_for("admin_dashboard", msg="✅ تم إعادة ربط Telegram Webhook بنجاح."))
    return redirect(url_for("admin_dashboard", msg=f"⚠️ فشل إعادة الربط: {tg_res.get('description')}"))


@app.route("/admin/delete", methods=["POST"])
def admin_delete():
    if not is_admin_authorized():
        return "غير مصرح", 403
    token = request.form.get("token", "").strip()

    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("DELETE FROM chat_history WHERE bot_token = %s", (token,))
        cur.execute("DELETE FROM leads WHERE bot_token = %s", (token,))
        cur.execute("DELETE FROM client_portal_tokens WHERE bot_token = %s", (token,))
        cur.execute("DELETE FROM clients WHERE bot_token = %s", (token,))
        conn.commit()
        cur.close()
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error(f"Delete error: {e}")
    finally:
        release_db_connection(conn)

    return redirect(url_for("admin_dashboard", msg="🗑️ تم حذف البوت وسجله بنجاح."))


# ---------------------------------------------------------------
# [إصلاح أمني] مسار المعاينة التجريبية: يستعمل demo_key العشوائي بدل التوكن
# ---------------------------------------------------------------
@app.route("/client/demo/<demo_key>/<sender_chat_id>/<sig>", methods=["GET"])
def client_demo_user_dashboard(demo_key, sender_chat_id, sig):
    client_info = get_client_by_demo_key(demo_key)
    if not client_info or not verify_demo_user_token(demo_key, sender_chat_id, sig):
        return "رابط المعاينة غير صالح أو منتهي.", 403

    if not client_info.get("is_active"):
        return "البوت التجريبي غير متاح حالياً.", 404

    bot_token = str(client_info["bot_token"]).strip()

    conn = None
    leads = []
    unread_count = 0
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT * FROM leads WHERE bot_token = %s AND sender_chat_id = %s ORDER BY id DESC LIMIT 50",
            (bot_token, str(sender_chat_id).strip())
        )
        raw_leads = cur.fetchall()
        cur.close()

        for r in raw_leads:
            item = dict(r)
            item["is_sample"] = False
            leads.append(item)

        unread_count = sum(1 for r in leads if not r.get("is_read"))

        # عرض إشعار توضيحي ثابت للقراءة فقط في كل بوت تجريبي ليرى العميل كيف يصل الإشعار
        sample_notification = {
            "is_sample": True,
            "is_read": False,
            "platform": client_info.get("platform") or "telegram",
            "sender_label": "نموذج إشعار زبون (عرض توضيحي)",
            "sender_chat_id": "DEMO-PREVIEW",
            "message_text": (
                "🔔 هكذا يصل الإشعار لصاحب المشروع عند اكتمال طلب أو استفسار زبون:\n"
                "• الاسم: محمد (مثال)\n"
                "• الولاية: سطيف\n"
                "• المنتج: حذاء رياضي، اللون أسود، المقاس 42\n"
                "• الهاتف: 05XXXXXXXX"
            ),
            "created_at": "معاينة للقراءة فقط"
        }
        leads.append(sample_notification)
    except Exception as e:
        logger.error(f"Demo user portal error: {e}")
    finally:
        release_db_connection(conn)

    return render_template_string(
        CLIENT_PORTAL_HTML,
        client_name=f"{client_info['client_name']} (اللوحة التجريبية — للقراءة فقط)",
        platform=client_info.get("platform") or "telegram",
        is_active=bool(client_info.get("is_active")),
        leads=leads,
        unread_count=unread_count,
        show_full_controls=False,
        msg="لوحة معاينة تجريبية للقراءة فقط: تعرض شكل الإشعارات والطلبات الخاصة بك دون إمكانية التعديل أو التحكم."
    )


@app.route("/client/login/<access_token>", methods=["GET"])
def client_portal_login(access_token):
    info = validate_portal_access_token(access_token)
    if not info:
        return "رابط الدخول غير صالح أو تم إبطاله.", 403

    clear_admin_session_keys()
    session["session_owner"] = "client"
    session["client_auth"] = True
    session["client_bot_token"] = info["bot_token"]
    return redirect(url_for("client_portal_dashboard"))


@app.route("/client/logout", methods=["GET"])
def client_portal_logout():
    clear_client_session_keys()
    return "تم تسجيل الخروج من واجهة الإشعارات بنجاح.", 200


@app.route("/client/dashboard", methods=["GET"])
def client_portal_dashboard():
    bot_token = get_authorized_client_bot_token()
    if not bot_token:
        return "غير مصرح بالدخول. يرجى استخدام رابط الدخول الخاص بحسابك.", 403

    client_info = get_client(bot_token)
    if not client_info:
        return "حساب البوت غير موجود.", 404

    msg = request.args.get("msg", "")
    conn = None
    leads = []
    unread_count = 0
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT * FROM leads WHERE bot_token = %s ORDER BY id DESC LIMIT 100",
            (bot_token,)
        )
        leads = cur.fetchall()

        cur.execute(
            "SELECT COUNT(*) AS cnt FROM leads WHERE bot_token = %s AND is_read = FALSE",
            (bot_token,)
        )
        r_unread = cur.fetchone()
        unread_count = r_unread["cnt"] if r_unread else 0
        cur.close()
    except Exception as e:
        logger.error(f"Client portal load error: {e}")
    finally:
        release_db_connection(conn)

    return render_template_string(
        CLIENT_PORTAL_HTML,
        client_name=client_info["client_name"],
        platform=client_info.get("platform") or "telegram",
        is_active=bool(client_info.get("is_active")),
        leads=leads,
        unread_count=unread_count,
        show_full_controls=True,
        msg=msg
    )


@app.route("/client/notifications-status", methods=["GET"])
def client_notifications_status():
    bot_token = get_authorized_client_bot_token()
    if not bot_token:
        return jsonify({"error": "unauthorized"}), 403

    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT COUNT(*) AS cnt FROM leads WHERE bot_token = %s AND is_read = FALSE",
            (bot_token,)
        )
        row_u = cur.fetchone()
        unread_count = row_u["cnt"] if row_u else 0

        cur.execute(
            "SELECT platform, message_text, created_at FROM leads WHERE bot_token = %s ORDER BY id DESC LIMIT 1",
            (bot_token,)
        )
        latest = cur.fetchone()
        cur.close()
        return jsonify({
            "unread_count": unread_count,
            "latest": dict(latest) if latest else None
        })
    except Exception as e:
        logger.error(f"Error fetching client notification status: {e}")
        return jsonify({"unread_count": 0, "latest": None})
    finally:
        release_db_connection(conn)


@app.route("/client/mark-read", methods=["POST"])
def client_mark_read():
    bot_token = get_authorized_client_bot_token()
    if not bot_token:
        return "غير مصرح", 403

    conn = None
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "UPDATE leads SET is_read = TRUE WHERE bot_token = %s AND is_read = FALSE",
            (bot_token,)
        )
        conn.commit()
        cur.close()
    except Exception as e:
        if conn:
            conn.rollback()
        logger.error(f"Error marking client leads read: {e}")
    finally:
        release_db_connection(conn)

    return redirect(url_for("client_portal_dashboard", msg="تم تحديد جميع إشعارات بوتك كمقروءة."))


@app.route("/client/export-leads", methods=["GET"])
def client_export_leads():
    bot_token = get_authorized_client_bot_token()
    if not bot_token:
        return "غير مصرح", 403

    conn = None
    rows = []
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute(
            "SELECT id, platform, sender_chat_id, sender_label, message_text, is_read, created_at FROM leads WHERE bot_token = %s ORDER BY id DESC",
            (bot_token,)
        )
        rows = cur.fetchall()
        cur.close()
    except Exception as e:
        logger.error(f"Client export error: {e}")
    finally:
        release_db_connection(conn)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["ID", "Platform", "Sender ID", "Sender Label", "Message", "Is Read", "Created At"])
    for r in rows:
        writer.writerow([
            r["id"], r["platform"], r["sender_chat_id"],
            r["sender_label"], r["message_text"], r["is_read"], r["created_at"]
        ])

    return Response(
        output.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=client_bot_notifications.csv"}
    )


@app.route("/webhook/<bot_token>", methods=["POST"])
def telegram_webhook(bot_token):
    client_data = get_client(bot_token)
    if not client_data or not client_data.get("is_active"):
        return "Bot inactive", 200

    update_json = request.get_json(silent=True)
    if not update_json:
        return "Invalid payload", 400

    update = telebot.types.Update.de_json(update_json)
    if not update.message or not update.message.text:
        return "OK", 200

    chat_id = str(update.message.chat.id)
    user_text = update.message.text.strip()
    bot = telebot.TeleBot(bot_token)
    markup = build_telegram_keyboard(client_data)
    host_url = (PUBLIC_BASE_URL or request.host_url).rstrip("/").replace("http://", "https://")

    sender_name = (update.message.from_user.first_name if update.message.from_user else "") or "مستخدم"
    sender_user = f"@{update.message.from_user.username}" if (update.message.from_user and update.message.from_user.username) else "بدون يوزر"
    sender_label = f"{sender_name} ({sender_user})"
    is_admin_user = chat_id in UNLIMITED_CHAT_IDS

    if user_text == "/start":
        limit_text = "" if is_admin_user else f"\nلديك {DEMO_QUESTION_LIMIT} رسائل في هذه الجلسة التجريبية؛"
        welcome = client_data.get("welcome_message") or (
            f"أهلاً بك في {client_data['client_name']}! 👋\n"
            f"أنا مساعدك الذكي المتخصص في تصميم البوتات الذكية للأعمال.{limit_text}\n"
            f"أخبرني ما هو مشروعك وما الذي تريده في البوت الخاص بك؟"
        )
        bot.send_message(chat_id, welcome, reply_markup=markup)
        return "OK", 200

    if user_text == "👁️ لوحتي التجريبية":
        demo_url = build_demo_user_portal_url(host_url, bot_token, chat_id)
        if demo_url:
            bot.send_message(
                chat_id,
                f"👁️ هذه اللوحة التجريبية للقراءة فقط لترى كيف تصل الإشعارات والطلبات:\n{demo_url}",
                reply_markup=markup
            )
        else:
            bot.send_message(
                chat_id,
                "⚠️ تعذر توليد رابط المعاينة حالياً؛ تأكد من ضبط PUBLIC_BASE_URL في متغيرات البيئة.",
                reply_markup=markup
            )
        return "OK", 200

    if user_text == "🔄 محادثة جديدة":
        clear_user_context_keep_quota(bot_token, chat_id)
        bot.send_message(chat_id, "تم تجديد سياق المحادثة. تفضل بطرح تفاصيل مشروعك:", reply_markup=markup)
        return "OK", 200

    if user_text == "📞 تواصل مع موظف":
        handle_incoming_notification(
            client_data,
            "telegram",
            chat_id,
            sender_label,
            "📞 طلب تواصل مباشر: العميل ضغط على زر (تواصل مع موظف).",
            is_urgent=True
        )
        bot.send_message(
            chat_id,
            "تم إرسال طلب تواصلك بنجاح. سيتواصل معك المختص في أقرب وقت.",
            reply_markup=markup
        )
        return "OK", 200

    bot.send_chat_action(chat_id, "typing")
    reply_text = generate_ai_reply(
        client_data, chat_id, user_text,
        platform="telegram", sender_label=sender_label, base_url=host_url
    )
    bot.send_message(chat_id, reply_text, reply_markup=markup)
    return "OK", 200


@app.route("/webhook/whatsapp", methods=["GET", "POST"])
def whatsapp_webhook():
    if request.method == "GET":
        mode = request.args.get("hub.mode")
        token = request.args.get("hub.verify_token")
        challenge = request.args.get("hub.challenge")
        if mode == "subscribe" and token == META_VERIFY_TOKEN:
            return challenge, 200
        return "Forbidden", 403

    raw_body = request.get_data()
    if not verify_meta_signature(raw_body, request.headers.get("X-Hub-Signature-256", "")):
        return "Invalid signature", 403

    data = request.get_json(silent=True) or {}
    try:
        for entry in data.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {})
                phone_number_id = (value.get("metadata") or {}).get("phone_number_id")
                for message in value.get("messages", []):
                    if message.get("type") == "text" and phone_number_id:
                        sender_phone = str(message.get("from", ""))
                        user_text = (message.get("text") or {}).get("body", "").strip()
                        if not user_text:
                            continue

                        client_data = get_client(phone_number_id)
                        if client_data and client_data.get("is_active") and client_data.get("extra_token"):
                            reply_text = generate_ai_reply(
                                client_data, sender_phone, user_text,
                                platform="whatsapp", sender_label=f"WhatsApp ({sender_phone})"
                            )
                            wa_url = f"https://graph.facebook.com/v18.0/{phone_number_id}/messages"
                            headers = {
                                "Authorization": f"Bearer {client_data['extra_token']}",
                                "Content-Type": "application/json"
                            }
                            payload = {
                                "messaging_product": "whatsapp",
                                "to": sender_phone,
                                "text": {"body": reply_text}
                            }
                            requests.post(wa_url, headers=headers, json=payload, timeout=10)
    except Exception as e:
        logger.error(f"WhatsApp webhook error: {e}")

    return "OK", 200


@app.route("/webhook/instagram", methods=["GET", "POST"])
def instagram_webhook():
    if request.method == "GET":
        mode = request.args.get("hub.mode")
        token = request.args.get("hub.verify_token")
        challenge = request.args.get("hub.challenge")
        if mode == "subscribe" and token == META_VERIFY_TOKEN:
            return challenge, 200
        return "Forbidden", 403

    raw_body = request.get_data()
    if not verify_meta_signature(raw_body, request.headers.get("X-Hub-Signature-256", "")):
        return "Invalid signature", 403

    data = request.get_json(silent=True) or {}
    try:
        for entry in data.get("entry", []):
            ig_id = str(entry.get("id", ""))
            for event in entry.get("messaging", []):
                sender_id = str((event.get("sender") or {}).get("id", ""))
                message = event.get("message") or {}
                if message.get("is_echo"):
                    continue
                user_text = (message.get("text") or "").strip()
                if sender_id and user_text and ig_id:
                    client_data = get_client(ig_id)
                    if client_data and client_data.get("is_active") and client_data.get("extra_token"):
                        reply_text = generate_ai_reply(
                            client_data, sender_id, user_text,
                            platform="instagram", sender_label=f"Instagram ({sender_id})"
                        )
                        ig_url = f"https://graph.facebook.com/v18.0/{ig_id}/messages"
                        headers = {
                            "Authorization": f"Bearer {client_data['extra_token']}",
                            "Content-Type": "application/json"
                        }
                        payload = {
                            "recipient": {"id": sender_id},
                            "message": {"text": reply_text}
                        }
                        requests.post(ig_url, headers=headers, json=payload, timeout=10)
    except Exception as e:
        logger.error(f"Instagram webhook error: {e}")

    return "OK", 200


@app.route("/api/webchat/<site_id>", methods=["POST"])
def webchat_api(site_id):
    client_data = get_client(site_id)
    if not client_data or not client_data.get("is_active"):
        return jsonify({"error": "Bot inactive or not found"}), 404

    payload = request.get_json(silent=True) or {}
    user_text = str(payload.get("message", "")).strip()
    session_id = str(payload.get("session_id", "")).strip() or (get_client_ip() or "web_visitor")

    rate_key = f"{site_id}:{session_id}:{get_client_ip()}"
    if is_webchat_rate_limited(rate_key):
        return jsonify({"error": "Too many requests. Please slow down."}), 429

    if not user_text:
        return jsonify({"error": "Empty message"}), 400

    reply_text = generate_ai_reply(
        client_data, session_id, user_text,
        platform="web", sender_label=f"زائر الموقع ({session_id})"
    )
    return jsonify({"reply": reply_text}), 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)



