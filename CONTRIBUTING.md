# Contributing

```bash
python -m venv .venv && . .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
python -m pytest            # about a minute, no internet, no Telegram account
ruff check .
python -m telebatch demo    # the dashboard on http://localhost:8080
```

* Read [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), above all "Rules worth keeping".
* A bug fix comes with a test that fails without it.
* Never block the event loop: no `time.sleep`, no synchronous HTTP, no big file reads in
  a coroutine.
* Text for people is short, says what happened and what to do.
* No secrets, tokens, cookies or private links in code, tests or issues.
* Nothing that gets around DRM, paywalls or access controls.

The tests run the real code: real SQLite, real scheduler, a real web server; only
Telegram is pretended. `tests/helpers.py` has the building blocks.
