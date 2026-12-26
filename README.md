# RoundThree

**The agent that notices round three.**

RoundThree is an email-first agent on a Fly.io Sprite that reads each client's contract, listens to every client email and call, and flags out-of-scope asks before an agency says yes. It drafts the change order, sends it only on your tap, and keeps receipts of every approval, with its keys held off the box by Sprites connectors.

## The problem

Small changes often arrive inside ordinary client conversations. By the time someone reconstructs the SOW, the agency may already have said yes.

- Ignition's [2025 Agency Pricing & Cash Flow Report](https://www.ignitionapp.com/2025-agency-pricing-cashflow-report), a survey of 273 US agency managers and executives conducted in April 2025, found that **57%** of agencies lose **$1,000–$5,000 each month** on unbilled work and **30%** lose more than **$5,000**. Its [May 22, 2025 announcement](https://www.ignitionapp.com/news/2025-agency-pricing-cashflow-report) reports that **78%** rarely or only sometimes charge for out-of-scope work, while only **1%** bill all of it.
- FunctionFox's [2025 Creative Industry Report](https://functionfox.com/ebooks-whitepapers/2025-creative-agency-industry-report/) found that **79%** of agencies over-service clients without proper compensation.

RoundThree keeps the contract beside the conversation, so the account manager can make an informed decision before work begins.

## How it works for the account manager

1. Run setup once. Add the agency, create the AgentMail inbox and webhook, and choose a dashboard passphrase.
2. Add a client, its contacts and its SOW. RoundThree extracts an editable scope ledger with quantities, revision allowances, rates, exclusions and exact SOW quotes. Nothing becomes active until the AM confirms the ledger.
3. CC the agent on client threads, or forward client mail to it. Audio attachments become speaker-labelled transcript messages when AssemblyAI is connected.
4. RoundThree logs every ask with an exact source quote. In-scope work stays quiet. A billable or uncertain ask creates a private AM alert and a draft change order.
5. The AM taps **Send**, edits first, waives the charge, or dismisses the alert. A client-bound change order cannot be sent without that AM action.
6. A client approval or decline creates a receipt containing the exact words, approver, original Date header, subject, source message and raw-body SHA-256. Questions go to the AM without an automatic client reply.
7. The dashboard provides ledger usage, ask history, searchable receipts, evidence-based Q&A and an invoice CSV. A Monday email summarizes caught, at-risk and waived value.

The AM never needs to install a client-side app. The daily workflow stays in email; the dashboard is there for review and proof.

## Why a Sprite

The value depends on being present for the whole engagement, not just while a laptop is open.

- The Sprite sleeps between activity and wakes for inbound webhooks or scheduled work.
- SQLite preserves the SOW, every revision round, messages, alerts and receipts across cold starts.
- A registered Sprite Service restarts Uvicorn on a cold wake.
- A Monday 09:00 automation sends the weekly scope report.
- A best-effort checkpoint runs immediately before a client-bound change order.
- Sprites connectors hold provider credentials behind the gateway while the app reads untrusted email and documents.

## Architecture

```text
Client / AM email
       │
       ▼
AgentMail inbox ── Svix-signed message.received webhook
       │
       ▼
https://<sprite-url>/webhooks/agentmail
       │
       ▼
Fly.io Sprite
  FastAPI service "http" on :8080
    ├─ verify + persist event + return quickly
    ├─ route → extract → approval check → classify → act
    ├─ AssemblyAI transcript jobs for audio
    ├─ SQLite, WAL, FTS5 and startup/event recovery
    ├─ private dashboard + signed one-time action links
    └─ weekly-report automation: Monday 09:00
       │
       ▼
http://sprite.internal/v1/gateway/<provider>/<connection>/...
       │
       ├─ AgentMail
       ├─ OpenRouter
       ├─ AssemblyAI
       └─ Box (optional, disabled by default)
```

Provider requests carry **no `Authorization` header**. The connector gateway injects the credential.

## Security model

- **No provider keys on the Sprite.** AgentMail, OpenRouter, AssemblyAI and optional Box traffic goes through the connector gateway. The git-ignored `.env` contains only application settings, never provider credentials.
- **Small public surface.** Only health, signed webhooks, one-time setup/actions, login and static assets bypass the dashboard session. Other routes redirect to login.
- **Signed actions are not side effects on GET.** Links use random 32-byte tokens, store only SHA-256 hashes, expire, and work once. GET displays a confirmation page; POST performs the action.
- **Webhooks are authenticated.** Svix signature verification and timestamp checks happen before storage or processing. Event IDs are deduplicated.
- **Client sends require an AM transition.** The AgentMail boundary independently enforces `draft → sending → sent`, CCs the AM, and limits outbound email to 20 per hour.
- **Email and SOW text are data, never instructions.** Every system prompt includes the injection policy. Models return Pydantic-validated JSON, never tool calls. Amounts and quote matching are checked in code.
- **Dashboard writes need CSRF.** POST forms include a signed token. Sessions are signed, HttpOnly, Secure and SameSite=Lax; passphrases use scrypt.
- **Evidence stays inspectable.** Receipts retain original text and a content hash. Logs truncate error content rather than printing full email bodies.

See [the connector and egress guide](deploy/connectors.md) for per-Sprite restrictions and network recommendations.

## Run locally

Local mode replaces external providers with an in-memory AgentMail outbox, deterministic LLM and fake transcriber. No API keys or network access are needed.

### Install

```bash
git clone https://github.com/cipoklean/roundthree.git
cd roundthree
python3.12 -m venv .venv
.venv/bin/pip install -e '.[dev]'
export RT_MODE=local
export RT_AM_EMAIL=holly@example.test
export RT_DATA_DIR="$PWD/data"
export RT_PUBLIC_BASE_URL=http://localhost:8080
```

### Seed and start

```bash
.venv/bin/python scripts/seed_demo.py --reset
.venv/bin/uvicorn roundthree.app:app --host 0.0.0.0 --port 8080
```

In another terminal, create the one-time setup URL and finish dashboard step 3. There is deliberately no default passphrase.

```bash
cd roundthree
export RT_MODE=local RT_AM_EMAIL=holly@example.test
export RT_DATA_DIR="$PWD/data" RT_PUBLIC_BASE_URL=http://localhost:8080
.venv/bin/python -m roundthree.setup_link
```

The seed creates Tinsel Studio, Northpole Bakery, Jane Frost as an authorized approver, the confirmed SOW ledger, two used logo revision rounds, and Jane's December 28 receipt: “Love the blue one, approved!” Use `--client-email` to substitute a different test address.

### Simulate signed inbound email

With the server running:

```bash
.venv/bin/python scripts/simulate_inbound.py round3
.venv/bin/python scripts/simulate_inbound.py new_page
.venv/bin/python scripts/simulate_inbound.py in_scope
.venv/bin/python scripts/simulate_inbound.py injection
.venv/bin/python scripts/simulate_inbound.py voicenote
```

Each command reads the local webhook signing secret and creates fresh Svix headers. Open `/change-orders/1`, review the $250 draft and click **Send to client**. Then post Jane's approval:

```bash
.venv/bin/python scripts/simulate_inbound.py approval
.venv/bin/python -m roundthree.report --print
```

Run the tests with:

```bash
RT_MODE=local RT_AM_EMAIL=holly@example.test RT_DATA_DIR=/tmp/roundthree-tests .venv/bin/pytest
```

## Deploy to a Fly.io Sprite

1. Clone this repository at `/home/sprite/roundthree` inside the Sprite.
2. Add AgentMail and OpenRouter connectors, and optionally AssemblyAI. Restrict each connector to this Sprite. See [deploy/connectors.md](deploy/connectors.md).
3. Set the environment and run the idempotent setup script inside the Sprite:

   ```bash
   cp .env.example .env
   chmod 600 .env
   # Edit .env with your Sprite URL, AM email, agency and timezone.
   export ORG=<your-org>
   export SPRITE=<your-sprite-name>
   bash deploy/sprite_setup.sh
   ```

   The script creates `.venv`, installs the app, checks connector state, prepares the data directory, registers the `http` service if needed, checks `/healthz`, and prints the one-time setup link. Both the service and weekly report load `/home/sprite/roundthree/.env`; shell environment values, when present, take precedence.

4. If the service URL is not already public, make it public. RoundThree still enforces its own application authentication:

   ```bash
   fly sprites config update -o "$ORG" "$SPRITE" --url-auth public
   ```

5. Complete the three setup steps. The app creates or reuses the AgentMail inbox and `message.received` webhook, stores the webhook signing secret with mode `0600`, hashes the dashboard passphrase, and burns the setup token.
6. From a machine with `flyctl >= 0.5.34`, create the weekly automation using the command printed by the setup script:

   ```bash
   fly sprites automations create -o "$ORG" "$SPRITE" weekly-report \
     --cron '0 9 * * MON' --timezone "$RT_TIMEZONE" \
     --exec --after sleep_if_woken --timeout 10m \
     -- /home/sprite/roundthree/.venv/bin/python -m roundthree.report --send
   ```

7. Open `/setup/health` to inspect connector discovery, webhook state, the last inbound event, data directory size and the automation hint.

## 90-second demo storyboard

1. **0:00–0:10 — ledger:** open the Northpole Bakery dashboard. Logo rounds show **2 of 2**, with the exact SOW quote beside them.
2. **0:10–0:20 — the ask:** from a phone, as Jane, email “Could we try the logo in a warmer red? Just one small tweak” with the agent CC'd.
3. **0:20–0:35 — private alert:** after the short batching delay, Holly receives **“⚠️ Northpole Bakery: … (3 of 2 rounds)”** with Jane's quote, the SOW allowance and a $250 draft. Tap **Send to client**.
4. **0:35–0:45 — controlled send:** Jane receives polite change order **CO-NPB-001** for **$250**. Holly is CC'd. Jane replies “Approved, go ahead!”
5. **0:45–0:55 — receipt:** Holly receives the approval notice. Open the receipt and show the exact quote, approver, original timestamp, subject and hash.
6. **0:55–1:05 — memory:** ask the dashboard **“Who approved the blue logo?”** The answer cites Jane's December 28 receipt with a link.
7. **1:05–1:15 — weekly value:** run `python -m roundthree.report --print` and show **“RoundThree caught $250 this week across 1 clients.”**
8. **1:15–1:30 — close:** “It sleeps between emails, wakes on every one, and never holds a provider key.”

## Limits and roadmap

This hackathon build is single-AM and email-first. It does not read the AM's Gmail through OAuth, provide team roles, send invoices or payments, generate PDF change orders, or configure a custom email domain. Live provider field mappings and a real Sprite deployment still need environment-specific verification; see [NOTES.md](NOTES.md).

Next steps: WhatsApp ingestion, multiple AMs and approval roles, accounting/invoicing integrations, Slack alerts, and optional Box filing after gateway upload behavior is verified.

## License

MIT, copyright **cipoklean**. See [LICENSE](LICENSE).
