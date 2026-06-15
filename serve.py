"""
serve.py — Production entrypoint for Staging Hub under waitress + NSSM.

WHY THIS FILE EXISTS
  Waitress imports `app` from app.py and serves it. It does NOT execute
  app.py's `if __name__ == "__main__":` block, so all the old startup
  code that lived there would never run in production. app.py now runs
  its startup (`_ensure_bootstrap()`) at IMPORT time, so simply importing
  `app` below is what boots the cache, HMS browsers, and backup scheduler.

USAGE (NSSM "Application" tab)
  Path:       <python.exe>            e.g. C:\\path\\to\\venv\\Scripts\\python.exe
  Arguments:  serve.py
  Startup dir:<folder containing serve.py / app.py>

  Equivalent manual run for testing:
      python serve.py

ENV VARS YOU CAN SET (NSSM "Environment" tab or a .env file)
  PORT                       default 5000
  WAITRESS_THREADS           default 8   (bump to 8-12 if many TIER-3 HMS hits)
  HMS_HEADLESS               set "true" under a service with no desktop
  HMS_BROWSER_PATH           full path to chrome.exe if the service account
                             can't find it on PATH
  HMS_CREDENTIALS            "user1,pass1|user2,pass2|user3,pass3"
                             (>=3 distinct accounts — one per browser)
  GOOGLE_SERVICE_ACCOUNT_FILE path to a service-account JSON (recommended for
                             headless; share the sheets with its email)
  STAGING_ALLOW_INTERACTIVE_AUTH  "true" ONLY when seeding token.json on a
                             machine with a browser; never on the service.
"""

import os
import sys
import time
import glob
import logging

# ── Purge rotated stderr/stdout NSSM logs older than 24 hours ────────────
def _cleanup_old_nssm_logs():
    log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
    cutoff = time.time() - 86400  # 24 hours ago
    for pattern in ("stderr-*.log", "stdout-*.log"):
        for f in glob.glob(os.path.join(log_dir, pattern)):
            try:
                if os.path.getmtime(f) < cutoff:
                    os.remove(f)
            except OSError:
                pass

_cleanup_old_nssm_logs()

# ── UTF-8 console so the emoji log lines don't crash on Windows ──────────
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)

# Importing `app` triggers app.py's module-level _ensure_bootstrap():
#   - cache.initialize()  (loads sheets into RAM, starts bg sync thread)
#   - start_hms_sync()    (3 Playwright browsers)
#   - daily backup scheduler
# Watch the log for "Cache READY" and "HMS Sync ENABLED" after start.
from app import app  # noqa: E402

from waitress import serve  # noqa: E402


def main():
    port = int(os.environ.get("PORT", "5000"))
    threads = int(os.environ.get("WAITRESS_THREADS", "8"))

    print("\n" + "=" * 55, flush=True)
    print("  🏭 STAGING HUB — waitress (production)", flush=True)
    print("=" * 55, flush=True)
    print(f"  Bind     : 0.0.0.0:{port}", flush=True)
    print(f"  Threads  : {threads}", flush=True)
    print("  Worker   : http://<this-host>:%d" % port, flush=True)
    print("  Dashboard: http://<this-host>:%d/dashboard" % port, flush=True)
    print("=" * 55 + "\n", flush=True)

    # channel_timeout: a generous ceiling so a slow TIER-3 HMS lookup on a
    # worker thread doesn't get the connection killed mid-request.
    serve(
        app,
        host="0.0.0.0",
        port=port,
        threads=threads,
        channel_timeout=120,
        ident="StagingHub",
    )


if __name__ == "__main__":
    main()