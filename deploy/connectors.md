# Sprites connectors and egress

Provider credentials belong in Sprites connectors, not in the repository, environment files or application settings. RoundThree discovers each connector at startup and calls its gateway without an `Authorization` header.

## Add a connector

In the Fly.io dashboard, open **your organization → Sprites → Connectors → Add connector**. After adding each connector, turn off **Allow all sprites** and grant access only to the Sprite running RoundThree.

| Connector | Credential | Required | Purpose |
|---|---|---:|---|
| AgentMail | AgentMail API key | Yes | Inbound inbox/webhook and outbound email |
| OpenRouter | Managed access or your OpenRouter key | Yes | SOW extraction, classification, drafts, approvals and Q&A |
| AssemblyAI | AssemblyAI API key | No | Call and voice-note transcription |
| Box | Box OAuth connection | No | Future SOW and receipt filing; disabled in this build |

Confirm the state from inside the Sprite:

```bash
sprite-env connectors find agentmail
sprite-env connectors find openrouter
sprite-env connectors find assemblyai
sprite-env connectors find box
```

A connected result includes `.connector.gateway_base_url`. `available`, `restricted` and `none` degrade gracefully; AgentMail or OpenRouter missing prevents useful real operation. `/setup/health` shows the same status and next-step information. Environment overrides `RT_GW_AGENTMAIL`, `RT_GW_OPENROUTER`, `RT_GW_ASSEMBLYAI` and `RT_GW_BOX` are available for controlled testing, not for bypassing credential handling.

Do not paste keys into `RT_*` variables. The only secrets RoundThree writes locally are its generated HMAC secret, the AgentMail webhook signing secret and the scrypt dashboard passphrase hash.

## Recommended egress policy

Apply the narrowest egress policy supported by the Sprite environment **after installation and health checks**:

1. Permit connector traffic to `sprite.internal` on the gateway's HTTP port.
2. During setup only, permit Python package installation to `pypi.org` and `files.pythonhosted.org`. Permit the Git host only while cloning or updating the repository.
3. Deny direct provider API egress from the application. Provider calls should resolve through the connector gateway, which holds the keys.
4. Keep the public inbound service URL enabled for AgentMail webhooks and the dashboard. Egress restriction does not replace application authentication.
5. Test cold wake, webhook delivery, report automation and connector health after applying the policy. Keep a recovery path through the Fly console before restricting network access.

This is a deployment recommendation, not an automated firewall change. Sprite networking and organization policy capabilities vary, so use the current Fly.io controls and document the resulting rule set with the deployment.

## Webhook and checkpoint notes

The AgentMail webhook must target `https://<sprite-url>/webhooks/agentmail` and subscribe only to `message.received`. The app verifies Svix signatures before accepting an event.

Before a client-bound change order, RoundThree makes a best-effort `sprite-env checkpoint create --comment "before CO-…"` call. A checkpoint failure does not silently authorize or block a send; the AM's explicit action remains the authorization boundary.
