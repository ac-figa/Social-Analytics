"""
Entrypoint for the Cloud Run Job that keeps one Google Sheet synced with
a single Instagram post's live comments -- see
instagramanalyticspipeline/docs/LIVE_COMMENTS_SHEET.md for how this gets
built, deployed, and scheduled hourly.

Reuses the SAME Instagram credentials already in Secret Manager for the
daily sync (sync-env-instagram) -- this needs nothing from Meta that the
daily job doesn't already have. The Sheets-specific settings (service
account key, target Sheet ID/tab, which post, when to stop) live in
their own secret (sync-env-live-comments) instead, so this feature's
temporary, contest-specific config never touches the permanent
daily-sync secret.

Both secrets' .env-style content gets concatenated into one file before
running -- they share no keys, so plain concatenation is enough, no real
merge needed. See syncjob/main.py for the twin of this pattern (that one
needs a per-secret dict because it also watches for TikTok's rotating
token; this job's secrets never change on their own, so it's simpler).
"""
import os
import subprocess
import sys
from pathlib import Path

from google.api_core.exceptions import NotFound
from google.cloud import secretmanager

REPO_ROOT = Path(__file__).resolve().parents[1]
GCP_PROJECT_ID = os.environ["GCP_PROJECT_ID"]
IG_DIR = REPO_ROOT / "instagramanalyticspipeline"
ENV_PATH = IG_DIR / ".env"

INSTAGRAM_SECRET = "sync-env-instagram"
LIVE_COMMENTS_SECRET = "sync-env-live-comments"

_sm_client = secretmanager.SecretManagerServiceClient()


def fetch_secret(secret_name: str) -> bytes | None:
    try:
        response = _sm_client.access_secret_version(
            name=f"projects/{GCP_PROJECT_ID}/secrets/{secret_name}/versions/latest"
        )
    except NotFound:
        return None
    return response.payload.data


def main() -> None:
    instagram_env = fetch_secret(INSTAGRAM_SECRET)
    live_comments_env = fetch_secret(LIVE_COMMENTS_SECRET)
    missing = [
        name
        for name, value in [(INSTAGRAM_SECRET, instagram_env), (LIVE_COMMENTS_SECRET, live_comments_env)]
        if value is None
    ]
    if missing:
        raise SystemExit(f"Missing required secret(s): {', '.join(missing)} -- see the setup doc.")

    ENV_PATH.write_bytes(instagram_env.rstrip(b"\n") + b"\n" + live_comments_env)

    proc = subprocess.run([sys.executable, "-m", "src.live_comments_sheet"], cwd=str(IG_DIR))
    raise SystemExit(proc.returncode)


if __name__ == "__main__":
    main()
