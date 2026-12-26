# RoundThree

RoundThree is an email-first scope and change-order agent for agency account managers.

## M1 local checks

Python 3.12 is required.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e '.[dev]'
RT_MODE=local RT_AM_EMAIL=am@example.test RT_DATA_DIR="$PWD/data" .venv/bin/pytest
RT_MODE=local RT_AM_EMAIL=am@example.test RT_DATA_DIR="$PWD/data" .venv/bin/uvicorn roundthree.app:app --host 0.0.0.0 --port 8080
```

`GET /healthz` reports the active mode and SQLite schema version. Local mode uses in-memory email, LLM, transcription, and Box fakes. Connector-backed implementations begin with M2.
