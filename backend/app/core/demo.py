"""Demo account constants (PRD §Users & access v2).

The seeded fixed-UUID row is the demo account (the baseline migration seeds these creds).
The frontend's "Try the demo" button logs in with them, and tests authenticate the
seeded user through the real login flow.

The password is intentionally public, so **the login is refused by default** —
:attr:`app.core.config.Settings.demo_login_permitted` requires an explicit
``DEMO_LOGIN_ENABLED`` on plain http (ADR-0003 §Demo account gate). Note the row is
``v1_user_id``, so whoever logs in as the demo owns whatever that row holds. If the argon2
hash in the baseline migration is ever regenerated, it must correspond to
:data:`DEMO_PASSWORD`.
"""

from __future__ import annotations

DEMO_EMAIL = "demo@fin-tracker.local"
DEMO_PASSWORD = "demofintracker"
