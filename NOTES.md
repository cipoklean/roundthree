# Implementation notes

## Verified locally

- The complete test suite runs in `RT_MODE=local` with deterministic provider fakes.
- Signed webhook ingestion, deduplication, stuck-event recovery, SOW review, classification, AM actions, client approval receipts, Q&A, audio processing and report totals have automated coverage.
- The demo fixtures use real Svix signatures. `voice-note.m4a` is a tiny valid AAC/M4A tone; local transcription deliberately returns the deterministic warmer-red transcript rather than performing speech recognition.

## Live integrations not yet verified

No live Sprite deployment or real provider end-to-end run has been completed in this environment. Before production use, verify the following against the connected accounts and current provider documentation:

- AgentMail response envelopes and field names for inbox/webhook creation, message retrieval, replies, attachment downloads and authentication results. The client accepts common `id`/`message_id`, `inbox_id`, `address`/`email`, wrapped and unwrapped variants, but exact live payloads may require adapter changes.
- AgentMail SPF/DKIM field names. AM email commands intentionally require explicit passing authentication fields; missing or unrecognized fields take the signed-confirmation path.
- OpenRouter model availability and JSON-object response behavior for the configured model IDs.
- AssemblyAI upload/transcript response fields and long-poll behavior through the connector gateway.
- Sprite Service and Automation CLI output on the target version. The setup script registers the service idempotently and prints the automation command because automation creation is performed from the owner's machine with flyctl.

## Decisions and deviations

- Alerts use the required 60-second persistent batching delay. The live storyboard's “about 10 seconds” is therefore not a guaranteed alert latency; email provider delivery time is additional.
- `/healthz` is intentionally public for the Sprite health check and exposes only service/database readiness, mode and schema version.
- Unauthenticated private routes use a 303 redirect to `/login`, matching the rest of the application's redirect behavior rather than the brief's illustrative 302.
- Optional Box filing remains off. The repository includes a local fake only; Box's separate upload host and gateway upload path have not been verified. No real SOW or receipt upload is attempted.
- The fake transcriber accepts decoded text for unit tests and otherwise returns a deterministic transcript. Real M4A speech recognition requires AssemblyAI.
- The app stores raw inbound event JSON and original email text as evidence. Protect the data directory and SQLite backups as client-confidential material.
- The one-hour outbound limit is persistent, but concurrent multi-process deployments would need a shared transactional counter around the check and insert. The supported deployment is one Uvicorn process per Sprite.
- SOW extraction and ask classification depend on model quality. Exact source quotes, editable ledgers, mandatory confirmation, low-confidence review and code-computed amounts are safeguards, not a substitute for AM judgment.
