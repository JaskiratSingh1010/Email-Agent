import os
import re
import sys
import json
import time
import email
import smtplib
import imaplib
import threading
from email.header import decode_header
from email.mime.text import MIMEText
from email.utils import parseaddr, formataddr, make_msgid
from datetime import datetime

from flask import Flask, render_template, request, jsonify
from groq import Groq
from dotenv import load_dotenv

# Load secrets from .env (sits next to this file) into the environment.
load_dotenv()

# Keep console logging from crashing on emoji/unicode on Windows (cp1252)
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

app = Flask(__name__)

# ─── CONFIG ───────────────────────────────────────────────
# Secrets are read from the .env file (see .env / .env.example). Never hardcode
# credentials here — keep them in .env so they stay out of source control.

# AI brain (free at console.groq.com) — already used by your other agents
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")

# ── WhatsApp (Twilio Sandbox — free at twilio.com/console) ──
TWILIO_ACCOUNT_SID = os.environ.get("TWILIO_ACCOUNT_SID", "")     # ACxxxxxxxx...
TWILIO_AUTH_TOKEN  = os.environ.get("TWILIO_AUTH_TOKEN", "")      # your auth token
TWILIO_WHATSAPP_FROM = os.environ.get("TWILIO_WHATSAPP_FROM", "whatsapp:+14155238886")  # Twilio sandbox number

# YOUR WhatsApp number (the one you used to join the sandbox), with country code.
# Drafts get sent here for approval, and commands are only accepted from this number.
# Auto-registered on first message if left as the placeholder.
OWNER_WHATSAPP = os.environ.get("OWNER_WHATSAPP", "whatsapp:+91")   # e.g. "whatsapp:+919812345678"

# ── Email (Gmail IMAP/SMTP — use a 16-char App Password) ────
# Make one at: myaccount.google.com/apppasswords  (needs 2FA on)
EMAIL_ADDRESS  = os.environ.get("EMAIL_ADDRESS", "")    # you@gmail.com
EMAIL_PASSWORD = os.environ.get("EMAIL_PASSWORD", "")   # app password (NOT your login password)
IMAP_HOST = "imap.gmail.com"
SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
EMAIL_POLL_SECONDS = 60                     # how often to check for new mail

# ── Your voice (so drafts sound like YOU, not a robot) ──────
USER_NAME = "Ziya"
USER_TONE = (
    "Warm, casual and friendly. Keep replies short and natural, like a real "
    "person texting. Use everyday language, no corporate fluff. Match the "
    "sender's energy. It's fine to use a light emoji when it fits."
)
# ──────────────────────────────────────────────────────────

client = Groq(api_key=GROQ_API_KEY)

# ── Pending drafts store (persisted to a JSON file) ─────────
STORE_FILE = "drafts.json"
MAX_NEW_PER_POLL = 5    # safety cap: never draft more than this in one poll
pending = {}            # id -> draft dict
seen_email_ids = set()  # Message-IDs already handled, to avoid duplicates
baseline_done = False   # have we ignored the pre-existing inbox backlog yet?
_lock = threading.Lock()


def _load_store():
    global pending, seen_email_ids, baseline_done, OWNER_WHATSAPP
    if os.path.exists(STORE_FILE):
        try:
            with open(STORE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            pending = data.get("pending", {})
            seen_email_ids = set(data.get("seen_email_ids", []))
            baseline_done = data.get("baseline_done", False)
            saved_owner = data.get("owner_whatsapp", "")
            if len(_digits(saved_owner)) >= 7:
                OWNER_WHATSAPP = saved_owner
        except Exception:
            pending, seen_email_ids, baseline_done = {}, set(), False


def _save_store():
    with _lock:
        try:
            with open(STORE_FILE, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "pending": pending,
                        "seen_email_ids": list(seen_email_ids),
                        "baseline_done": baseline_done,
                        "owner_whatsapp": OWNER_WHATSAPP,
                    },
                    f, ensure_ascii=False, indent=2,
                )
        except Exception as e:
            print(f"[store] save failed: {e}")


def _new_id():
    return datetime.now().strftime("%Y%m%d%H%M%S%f")


# ── THE BRAIN: draft a reply in the user's voice ────────────
def draft_reply(channel: str, sender: str, incoming: str, context: str = "") -> str:
    system = (
        f"You are the personal messaging assistant for {USER_NAME}. "
        f"Write a reply to an incoming {channel} message AS {USER_NAME}, in the "
        f"first person. Tone guide: {USER_TONE}\n"
        "Rules:\n"
        "- Reply ONLY with the message text. No preamble, no quotes, no 'Here is'.\n"
        "- Do not invent facts, appointments, prices or promises you can't know.\n"
        "- If the message needs info you don't have, write a friendly holding "
        "reply that the user can finish (e.g. ask a clarifying question).\n"
        "- Keep it concise and human."
    )
    user = f"From: {sender}\n"
    if context:
        user += f"Earlier in the conversation:\n{context}\n\n"
    user += f"Their message:\n{incoming}\n\nWrite my reply:"

    try:
        resp = client.chat.completions.create(
            model="llama-3.1-8b-instant",
            max_tokens=512,
            temperature=0.7,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        )
        text = (resp.choices[0].message.content or "").strip()
        # strip accidental wrapping quotes
        if len(text) >= 2 and text[0] in "\"'" and text[-1] in "\"'":
            text = text[1:-1].strip()
        return text or "(could not generate a draft — write your reply here)"
    except Exception as e:
        return f"(AI error: {e} — write your reply here)"


# ── THE BRAIN (compose mode): write a brand-new outbound email ──
# Used when the owner texts an instruction like:
#   "send a formal greeting mail to user005@jivo.in and ask about the meeting"
def draft_new_email(recipient: str, instructions: str):
    """Return (subject, body) for a fresh outbound email built from instructions."""
    system = (
        f"You are the personal email assistant for {USER_NAME}. "
        f"Write a brand-new outbound email AS {USER_NAME}, in the first person, "
        f"based on the owner's instructions below. Default tone guide: {USER_TONE}\n"
        "Rules:\n"
        "- Output EXACTLY in this format and nothing else:\n"
        "Subject: <a short, relevant subject line>\n"
        "<one blank line>\n"
        "<the full email body>\n"
        "- If the owner asks for a specific tone (e.g. 'formal'), follow that "
        "instead of the default tone.\n"
        "- Do not invent facts, dates, prices or promises you can't know. If a "
        "detail is missing, phrase it as a question to the recipient.\n"
        f"- End the body with a sign-off as {USER_NAME}.\n"
        "- No preamble like 'Here is the email' — start straight at 'Subject:'."
    )
    user = (
        f"Recipient: {recipient}\n"
        f"Owner's instructions:\n{instructions}\n\n"
        "Write the email now:"
    )
    try:
        resp = client.chat.completions.create(
            model="llama-3.1-8b-instant",
            max_tokens=700,
            temperature=0.7,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        )
        text = (resp.choices[0].message.content or "").strip()
    except Exception as e:
        return "(no subject)", f"(AI error: {e} — write your email here)"

    # Parse the "Subject: ..." first line; the rest (after a blank line) is the body.
    subject, body = "(no subject)", text
    m = re.match(r"\s*subject\s*:\s*(.+)", text, re.I)
    if m:
        subject = m.group(1).strip()
        nl = text.find("\n")
        body = text[nl + 1:].lstrip("\n") if nl != -1 else ""
    return subject, body.strip()


def add_pending(channel, sender, sender_name, incoming, reply_meta,
                draft=None, kind="reply", notify=True):
    d = {
        "id": _new_id(),
        "channel": channel,             # "whatsapp" | "email"
        "kind": kind,                   # "reply" (to incoming) | "compose" (new outbound)
        "sender": sender,               # raw address / number
        "sender_name": sender_name or sender,
        "incoming": incoming,
        # Replies are auto-drafted from the incoming message; composes pass draft= in.
        "draft": draft if draft is not None
                 else draft_reply(channel, sender_name or sender, incoming),
        "status": "pending",            # pending | sent | rejected
        "created": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "reply_meta": reply_meta,       # channel-specific data needed to send
    }
    pending[d["id"]] = d
    _save_store()
    print(f"[draft] new {channel} {kind} for {d['sender_name']}")
    if notify:
        notify_owner_new_draft(d)
    return d


# ── WHATSAPP: send via Twilio REST ──────────────────────────
def send_whatsapp(to: str, body: str):
    from twilio.rest import Client as TwilioClient
    tw = TwilioClient(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)
    to = to if to.startswith("whatsapp:") else f"whatsapp:{to}"
    tw.messages.create(from_=TWILIO_WHATSAPP_FROM, to=to, body=body)


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def _owner_set():
    # A real number has at least ~7 digits; the "whatsapp:+91" placeholder doesn't.
    return bool(TWILIO_ACCOUNT_SID and len(_digits(OWNER_WHATSAPP)) >= 7)


def _norm(num: str) -> str:
    """Compare WhatsApp numbers ignoring the 'whatsapp:' prefix and spaces."""
    return (num or "").replace("whatsapp:", "").replace(" ", "").strip()


def oldest_pending():
    items = sorted((d for d in pending.values() if d["status"] == "pending"),
                   key=lambda d: d["id"])
    return items[0] if items else None


def notify_owner_new_draft(d):
    """Ping the owner's WhatsApp with a new draft to approve."""
    if not _owner_set():
        return
    n_more = sum(1 for x in pending.values() if x["status"] == "pending") - 1
    icon = "📩" if d["channel"] == "email" else "💬"
    incoming = d["incoming"]
    if len(incoming) > 350:
        incoming = incoming[:350] + "…"
    msg = (
        f"{icon} New {d['channel']} from {d['sender_name']}:\n"
        f"\"{incoming}\"\n\n"
        f"✍️ My draft reply:\n\"{d['draft']}\"\n\n"
        f"Reply *1* to send · *2* to skip · or just type your own reply to send instead."
    )
    if n_more > 0:
        msg += f"\n\n({n_more} more waiting after this)"
    try:
        send_whatsapp(OWNER_WHATSAPP, msg)
    except Exception as e:
        print(f"[whatsapp] notify failed: {e}")


def deliver_draft(d, edited=None):
    """Actually send a draft out on its channel. Raises on failure."""
    if edited:
        d["draft"] = edited
    if d["channel"] == "whatsapp":
        send_whatsapp(d["reply_meta"]["to"], d["draft"])
    else:
        send_email(d["reply_meta"], d["draft"])
    d["status"] = "sent"
    d["sent_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    _save_store()


# ── EMAIL: poll inbox over IMAP, send via SMTP ──────────────
def _decode(s):
    if not s:
        return ""
    parts = decode_header(s)
    out = ""
    for text, enc in parts:
        out += text.decode(enc or "utf-8", "ignore") if isinstance(text, bytes) else text
    return out


def _plain_body(msg):
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition")):
                try:
                    return part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "ignore")
                except Exception:
                    continue
        return ""
    try:
        return msg.get_payload(decode=True).decode(msg.get_content_charset() or "utf-8", "ignore")
    except Exception:
        return msg.get_payload() or ""


# Skip marketing / automated / no-reply mail — only draft for real people.
_NOREPLY_PAT = re.compile(
    r"(no[-_.]?reply|do[-_.]?not[-_.]?reply|notif|mailer|bounce|newsletter|"
    r"updates?@|alerts?@|support@|info@|hello@|team@|automated)", re.I)

# Detect an owner "compose a new email" command (must contain BOTH an address
# and a send/compose-mail trigger, so it never hijacks a normal custom reply).
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_COMPOSE_RE = re.compile(
    r"\b(send|compose|write|draft|shoot|fire\s*off|new)\b.{0,40}\b(e?mails?|messages?)\b",
    re.I)


def is_compose_command(body: str) -> bool:
    return bool(_EMAIL_RE.search(body) and _COMPOSE_RE.search(body))


def is_bulk_or_automated(msg, from_addr: str) -> bool:
    # Bulk/marketing mail almost always carries an unsubscribe link.
    if msg.get("List-Unsubscribe") or msg.get("List-Id"):
        return True
    # Auto-generated mail flags itself in standard headers.
    if (msg.get("Auto-Submitted", "no") or "").lower() != "no":
        return True
    if (msg.get("Precedence", "") or "").lower() in ("bulk", "list", "junk"):
        return True
    if msg.get("X-Campaign") or msg.get("X-Mailer-Type") or msg.get("Feedback-ID"):
        return True
    # No-reply style sender addresses.
    if _NOREPLY_PAT.search(from_addr or ""):
        return True
    return False


def poll_email_once():
    global baseline_done
    if not (EMAIL_ADDRESS and EMAIL_PASSWORD):
        return 0
    found = 0
    try:
        M = imaplib.IMAP4_SSL(IMAP_HOST)
        M.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
        M.select("INBOX")
        # Gmail's "Primary" category only — excludes Promotions/Social/Updates tabs.
        # Falls back to a plain UNSEEN search on non-Gmail servers.
        try:
            status, data = M.search(None, "X-GM-RAW", "is:unread category:primary")
            if status != "OK" or not data or data[0] is None:
                raise Exception("X-GM-RAW unsupported")
        except Exception:
            status, data = M.search(None, "UNSEEN")

        if status == "OK":
            # Newest first, so the safety cap keeps the most recent mail.
            nums = list(reversed(data[0].split()))

            # FIRST RUN: don't reply to the whole existing inbox. Just remember
            # everything that's already here, then only draft mail that arrives later.
            if not baseline_done:
                if nums:
                    # One bulk fetch of all Message-IDs, then scan them out.
                    st, resp = M.fetch(b",".join(nums),
                                       "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)])")
                    if st == "OK":
                        for item in resp:
                            if isinstance(item, tuple) and item[1]:
                                for mid in re.findall(rb"(?i)Message-ID:\s*(<[^>]+>)", item[1]):
                                    seen_email_ids.add(mid.decode("ascii", "ignore"))
                baseline_done = True
                _save_store()
                print(f"[email] baseline set — ignoring {len(seen_email_ids)} existing emails; "
                      "will only draft NEW incoming mail")
                M.logout()
                return 0

            for num in nums:
                if found >= MAX_NEW_PER_POLL:
                    print(f"[email] hit cap of {MAX_NEW_PER_POLL} drafts this round; "
                          "the rest will be picked up next poll")
                    break
                # BODY.PEEK = don't mark as read; we only draft, user decides
                st, msg_data = M.fetch(num, "(BODY.PEEK[])")
                if st != "OK":
                    continue
                msg = email.message_from_bytes(msg_data[0][1])
                msg_id = msg.get("Message-ID", "")
                if not msg_id or msg_id in seen_email_ids:
                    continue

                from_name, from_addr = parseaddr(_decode(msg.get("From")))
                if is_bulk_or_automated(msg, from_addr):
                    seen_email_ids.add(msg_id)   # remember so we don't re-check it
                    continue
                seen_email_ids.add(msg_id)

                subject = _decode(msg.get("Subject")) or "(no subject)"
                body = _plain_body(msg).strip()[:4000]

                add_pending(
                    channel="email",
                    sender=from_addr,
                    sender_name=from_name or from_addr,
                    incoming=f"Subject: {subject}\n\n{body}",
                    reply_meta={
                        "to": from_addr,
                        "subject": subject,
                        "in_reply_to": msg_id,
                        "references": msg.get("References", msg_id),
                    },
                )
                found += 1
        M.logout()
    except Exception as e:
        print(f"[email] poll error: {e}")
    return found


def send_email(meta: dict, body: str):
    subject = meta.get("subject", "")
    # Only prefix "Re:" when this is an actual reply to incoming mail, not a new compose.
    if meta.get("in_reply_to") and subject and not subject.lower().startswith("re:"):
        subject = "Re: " + subject
    mime = MIMEText(body, "plain", "utf-8")
    mime["From"] = formataddr((USER_NAME, EMAIL_ADDRESS))
    mime["To"] = meta["to"]
    mime["Subject"] = subject
    mime["Message-ID"] = make_msgid()
    if meta.get("in_reply_to"):
        mime["In-Reply-To"] = meta["in_reply_to"]
        mime["References"] = meta.get("references", meta["in_reply_to"])
    s = smtplib.SMTP(SMTP_HOST, SMTP_PORT)
    s.starttls()
    s.login(EMAIL_ADDRESS, EMAIL_PASSWORD)
    s.sendmail(EMAIL_ADDRESS, [meta["to"]], mime.as_string())
    s.quit()


def email_poller():
    while True:
        try:
            n = poll_email_once()
            if n:
                print(f"[email] drafted {n} new repl{'y' if n == 1 else 'ies'}")
        except Exception as e:
            print(f"[email] loop error: {e}")
        time.sleep(EMAIL_POLL_SECONDS)


# ── FLASK ROUTES ────────────────────────────────────────────
@app.route("/")
def index():
    return render_template("index.html")


def _twiml(reply_text=None):
    if reply_text:
        safe = reply_text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return (f"<Response><Message>{safe}</Message></Response>", 200,
                {"Content-Type": "text/xml"})
    return ("<Response></Response>", 200, {"Content-Type": "text/xml"})


def _next_prompt():
    """If more drafts are waiting, describe the next one for the owner."""
    nxt = oldest_pending()
    if not nxt:
        return ""
    return (f"\n\n— Next: {nxt['channel']} from {nxt['sender_name']}\n"
            f"✍️ \"{nxt['draft']}\"\nReply 1 / 2 / your own text.")


# Twilio posts here when a WhatsApp message arrives.
# Messages from YOU (the owner) are approval commands; messages from anyone
# else are incoming messages we draft a reply to. We never auto-reply.
@app.route("/webhook/whatsapp", methods=["POST"])
def whatsapp_webhook():
    global OWNER_WHATSAPP
    body = request.form.get("Body", "").strip()
    sender = request.form.get("From", "")            # e.g. whatsapp:+9199...
    name = request.form.get("ProfileName", "") or sender.replace("whatsapp:", "")

    # ── First message ever → register that number as the owner ──
    if not _owner_set() and sender.startswith("whatsapp:"):
        OWNER_WHATSAPP = sender
        _save_store()
        print(f"[whatsapp] owner registered: {sender}")
        return _twiml(
            "✅ You're set as the owner! From now on I'll send new email & WhatsApp "
            "replies here for you to approve.\n\nReply *1* to send · *2* to skip · "
            "or type your own wording. (Send a test email to yourself to try it.)")

    # ── Owner approving/editing a draft from their phone ──
    if _owner_set() and _norm(sender) == _norm(OWNER_WHATSAPP):
        # ── Compose a brand-new outbound email on command ──
        # Checked BEFORE the approval logic so it works even when nothing is queued.
        if is_compose_command(body):
            recipient = _EMAIL_RE.search(body).group(0)
            try:
                subject, ebody = draft_new_email(recipient, body)
            except Exception as e:
                return _twiml(f"⚠️ Couldn't draft that email: {e}")
            new_d = add_pending(
                channel="email",
                sender=recipient,
                sender_name=recipient,
                incoming=f"(You asked me to email {recipient}.)\n{body}",
                reply_meta={"to": recipient, "subject": subject},  # no in_reply_to → new mail
                draft=ebody,
                kind="compose",
                notify=False,                 # we reply with the draft below instead
            )
            ahead = [x for x in pending.values()
                     if x["status"] == "pending" and x["id"] < new_d["id"]]
            if ahead:
                return _twiml(
                    f"📝 Drafted a new email to {recipient} (Subject: {subject}).\n"
                    f"It's queued behind {len(ahead)} other draft(s) — I'll show it "
                    f"when it's next in line. Approve drafts in order with *1* / *2*.")
            return _twiml(
                f"📝 New email drafted to {recipient}:\n"
                f"*Subject:* {subject}\n\n\"{ebody}\"\n\n"
                f"Reply *1* to send · *2* to discard · or type your own version.")

        d = oldest_pending()
        if not d:
            return _twiml("Nothing waiting right now ✅ I'll message you when a new "
                          "reply needs your approval.")
        cmd = body.lower()
        try:
            if cmd in ("1", "yes", "y", "send", "ok", "okay", "approve", "👍"):
                who = d["sender_name"]
                deliver_draft(d)
                return _twiml(f"✅ Sent to {who}." + _next_prompt())
            elif cmd in ("2", "no", "n", "skip", "reject", "cancel", "👎"):
                who = d["sender_name"]
                d["status"] = "rejected"; _save_store()
                return _twiml(f"❌ Skipped {who}'s message." + _next_prompt())
            else:
                who = d["sender_name"]
                deliver_draft(d, edited=body)          # send the owner's own wording
                return _twiml(f"✅ Sent your reply to {who}." + _next_prompt())
        except Exception as e:
            return _twiml(f"⚠️ Couldn't send: {e}")

    # ── Someone else messaged you → draft a reply (needs paid API for real friends;
    #    works in sandbox only for numbers that joined it) ──
    if body:
        add_pending(channel="whatsapp", sender=sender, sender_name=name,
                    incoming=body, reply_meta={"to": sender})
    return _twiml()


@app.route("/pending")
def list_pending():
    items = sorted(
        [d for d in pending.values() if d["status"] == "pending"],
        key=lambda d: d["id"], reverse=True,
    )
    history = sorted(
        [d for d in pending.values() if d["status"] != "pending"],
        key=lambda d: d["id"], reverse=True,
    )[:20]
    return jsonify({"pending": items, "history": history})


@app.route("/approve", methods=["POST"])
def approve():
    data = request.json or {}
    did = data.get("id")
    edited = (data.get("draft") or "").strip()
    d = pending.get(did)
    if not d or d["status"] != "pending":
        return jsonify({"error": "Not found or already handled"}), 404
    try:
        deliver_draft(d, edited=edited or None)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/reject", methods=["POST"])
def reject():
    data = request.json or {}
    d = pending.get(data.get("id"))
    if not d:
        return jsonify({"error": "Not found"}), 404
    d["status"] = "rejected"
    _save_store()
    return jsonify({"ok": True})


@app.route("/regenerate", methods=["POST"])
def regenerate():
    data = request.json or {}
    d = pending.get(data.get("id"))
    if not d:
        return jsonify({"error": "Not found"}), 404
    d["draft"] = draft_reply(d["channel"], d["sender_name"], d["incoming"])
    _save_store()
    return jsonify({"ok": True, "draft": d["draft"]})


@app.route("/check-email", methods=["POST"])
def check_email():
    n = poll_email_once()
    return jsonify({"ok": True, "new": n})


if __name__ == "__main__":
    _load_store()
    if EMAIL_ADDRESS and EMAIL_PASSWORD:
        threading.Thread(target=email_poller, daemon=True).start()
        print(f"[email] poller started (every {EMAIL_POLL_SECONDS}s)")
    else:
        print("[email] disabled — set EMAIL_ADDRESS / EMAIL_PASSWORD to enable")
    print("=" * 55)
    print("  Reply Agent — Draft Mode")
    print("  Dashboard:  http://localhost:5000")
    print("  WhatsApp webhook:  POST /webhook/whatsapp")
    print("=" * 55)
    app.run(debug=True, port=5000, use_reloader=False)
