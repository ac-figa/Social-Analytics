"""
Entrypoint for the Cloud Run Job that keeps one Google Sheet synced with
a single Instagram post's live comments -- see
instagramanalyticspipeline/docs/LIVE_COMMENTS_SHEET.md for how this gets
built, deployed, and scheduled hourly.

Reuses the SAME Instagram credentials already in Secret Manager for the
daily sync (sync-env-instagram) -- this needs nothing from Meta that the
daily job doesn't already have. The Sheets-specific settings (target
Sheet ID/tab, which post, when to stop) aren't secrets at all -- they're
set directly as env vars on the Cloud Run Job itself (see the setup
doc's Step 4), and live_comments_sheet.py reads them from there.
Auth to the Sheets API itself is via this job's attached service
account (Application Default Credentials, no key file -- see that
module's docstring for why).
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
    if instagram_env is None:
        raise SystemExit(f"Missing required secret: {INSTAGRAM_SECRET} -- see the setup doc.")

    ENV_PATH.write_bytes(instagram_env)

    proc = subprocess.run([sys.executable, "-m", "src.live_comments_sheet"], cwd=str(IG_DIR))
    raise SystemExit(proc.returncode)


if __name__ == "__main__":
    main()
