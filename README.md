# Reply Agent — Draft Mode (WhatsApp + Email)

A personal assistant that **reads your incoming WhatsApp & email, drafts a reply in your
voice, and waits for you to approve it** before sending. Nothing is sent automatically.

```
WhatsApp ─Twilio webhook─┐
                         ├─► Groq drafts reply ─► Review dashboard ─► you approve ─► it sends
Email ───IMAP poller─────┘
```

## 1. Install

```powershell
cd "c:\Users\JIVO\Desktop\agent\Reply_Agent"
pip install -r requirements.txt
```

## 2. Configure (edit the CONFIG block at the top of `reply_agent.py`)

| Setting | Where to get it |
|---|---|
| `GROQ_API_KEY` | Already filled (free, console.groq.com) |
| `EMAIL_ADDRESS` / `EMAIL_PASSWORD` | Your Gmail + a 16-char **App Password** from myaccount.google.com/apppasswords (needs 2-Step Verification on). **Not** your normal password. |
| `TWILIO_ACCOUNT_SID` / `TWILIO_AUTH_TOKEN` | twilio.com/console (free trial) |
| `USER_NAME` / `USER_TONE` | Make the drafts sound like *you* |

Email works with **just the email fields** — Twilio is only needed for WhatsApp.

## 3. Run

```powershell
python reply_agent.py
```

Open **http://localhost:5000** — the review dashboard. New emails appear automatically
(polled every 60s); click **Check email now** to poll instantly.

## 4. Hook up WhatsApp (Twilio Sandbox — free, no Meta approval)

1. Twilio Console → Messaging → **Try it out → WhatsApp Sandbox**.
2. Join the sandbox by sending the given code to the sandbox number from your phone.
3. Expose your local server so Twilio can reach it:
   ```powershell
   ngrok http 5000
   ```
4. In the sandbox settings, set **"When a message comes in"** to:
   `https://<your-ngrok>.ngrok-free.app/webhook/whatsapp`  (method: POST)
5. Text the sandbox number once — that **registers your number as the owner**. From then on,
   every new draft is pinged to your WhatsApp for approval.

## Approve from WhatsApp (no dashboard needed)

When a new draft is ready, the agent messages your WhatsApp with the incoming message and
its proposed reply. You respond:

- **`1`** (or `yes`/`send`) → send the draft as-is
- **`2`** (or `no`/`skip`) → skip it
- **type your own text** → send your wording instead

Drafts are handled oldest-first, and after each action it shows you the next one waiting.

## How draft mode works

- WhatsApp messages hit `/webhook/whatsapp`. Messages **from you** are treated as approval
  commands; messages from anyone else become a draft. The agent never auto-replies.
- **Only new mail is drafted.** On first run it baselines your existing inbox and ignores it,
  then drafts only messages that arrive afterwards.
- **Promotional/automated mail is skipped** — Gmail *Primary* category only, plus anything
  with an unsubscribe link or a `no-reply`-style sender. Max **5 drafts per poll** (safety cap).
- Emails are read with `BODY.PEEK` so they're **not marked as read** — you decide.
- Drafts persist to `drafts.json` (incl. the baseline + owner number), so state survives a restart.
- On approve: WhatsApp goes out via Twilio, email via SMTP (threaded as a proper `Re:` reply).

## Going to Auto-Send later

Flip the flow in `approve()` to run automatically inside `add_pending()` instead of
waiting for the dashboard. Keep a human in the loop until you trust the drafts.
