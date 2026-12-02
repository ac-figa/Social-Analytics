"""
Keeps a Google Sheet in sync with the live comments on one Instagram
post -- built for watching an active giveaway/contest without re-running
anything by hand: open the Sheet, see the current comments.

Columns: Username, Comment_ID, Comment, Timestamp.

Rewrites the sheet's data range from scratch on every run (clear, then
write) rather than appending -- a comment can be edited or deleted on
Instagram after being seen once, and a pure append-log would drift from
reality. Rows come back from get_all_comments() in the Graph API's own
order and aren't re-sorted here.

Self-limiting: once LIVE_COMMENTS_UNTIL has passed, a run does nothing
and exits 0 -- so a Cloud Scheduler job left running after the
monitoring window closes doesn't keep burning API calls forever.
Delete the Scheduler job once you're done watching to stop it for good.

Writing to Sheets uses a Google service account's own short-lived OAuth
token (via google-auth) and plain REST calls to the Sheets API -- no
heavy Google API client library, consistent with how every other API in
this codebase is called (see graph_client.py in this and the other
pipelines). See docs/LIVE_COMMENTS_SHEET.md for how to create that
service account and deploy this as an hourly Cloud Run Job.

Requires (see .env.example):
  GOOGLE_SHEETS_SERVICE_ACCOUNT_JSON  the service account key file's
                                       entire JSON content, as one value
  LIVE_COMMENTS_SHEET_ID              the target Sheet's ID (from its URL)
  LIVE_COMMENTS_SHEET_TAB             tab name to write into (default "Comments")
  LIVE_COMMENTS_UNTIL                 ISO timestamp -- stop updating after this

--permalink/--post-id and --sheet-id fall back to LIVE_COMMENTS_PERMALINK/
LIVE_COMMENTS_POST_ID/LIVE_COMMENTS_SHEET_ID so a Cloud Run Job can be
driven entirely by env vars (set once at job creation) with no args.

Run once (good for testing):
  python -m src.live_comments_sheet --permalink https://www.instagram.com/p/SHORTCODE/ \\
      --sheet-id 1aBcD...xyz

Run continuously, hourly, for N hours (local/manual use instead of Cloud Run):
  python -m src.live_comments_sheet --permalink ... --sheet-id ... --loop-hours 48
"""
import argparse
import json
import logging
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import google.auth.transport.requests
import requests
from google.oauth2 import service_account

from . import bigquery_store, config
from .comment_contest import _resolve_post_id
from .graph_client import InstagramGraphClient, TokenExpiredError

log = logging.getLogger(__name__)

_SHEETS_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
_SHEETS_VALUES_BASE = "https://sheets.googleapis.com/v4/spreadsheets"
_HEADER_ROW = ["Username", "Comment ID", "Comment", "Timestamp"]


def _sheets_access_token(service_account_json: str) -> str:
    info = json.loads(service_account_json)
    creds = service_account.Credentials.from_service_account_info(info, scopes=_SHEETS_SCOPES)
    creds.refresh(google.auth.transport.requests.Request())
    return creds.token


def _replace_sheet_contents(access_token: str, sheet_id: str, tab: str, rows: list) -> None:
    headers = {"Authorization": f"Bearer {access_token}"}
    encoded_tab = quote(tab, safe="")

    clear_resp = requests.post(
        f"{_SHEETS_VALUES_BASE}/{sheet_id}/values/{encoded_tab}:clear", headers=headers, timeout=30
    )
    if not clear_resp.ok:
        raise RuntimeError(f"Couldn't clear sheet '{tab}': {clear_resp.text}")

    write_resp = requests.put(
        f"{_SHEETS_VALUES_BASE}/{sheet_id}/values/{encoded_tab}!A1",
        headers=headers,
        params={"valueInputOption": "RAW"},
        json={"values": rows},
        timeout=30,
    )
    if not write_resp.ok:
        raise RuntimeError(f"Couldn't write sheet '{tab}': {write_resp.text}")


def _parse_until(raw: str):
    if not raw:
        return None
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _update_once(resolved_post_id: str, sheet_id: str, sheet_tab: str, service_account_json: str) -> int:
    graph_client = InstagramGraphClient()
    comments = list(graph_client.get_all_comments(resolved_post_id))
    log.info("Fetched %d comment(s) for Post_ID=%s.", len(comments), resolved_post_id)

    rows = [_HEADER_ROW]
    for c in comments:
        rows.append([c.get("username", ""), c["id"], c.get("text", ""), c.get("timestamp", "")])

    token = _sheets_access_token(service_account_json)
    _replace_sheet_contents(token, sheet_id, sheet_tab, rows)
    log.info("Updated sheet with %d comment(s).", len(comments))
    return len(comments)


def run(
    permalink: str = None,
    post_id: str = None,
    sheet_id: str = None,
    sheet_tab: str = None,
    loop_hours: float = None,
) -> int:
    service_account_json = config.GOOGLE_SHEETS_SERVICE_ACCOUNT_JSON
    if not service_account_json:
        log.error("Fatal: GOOGLE_SHEETS_SERVICE_ACCOUNT_JSON is not set (see .env.example).")
        return 1

    resolved_sheet_id = sheet_id or config.LIVE_COMMENTS_SHEET_ID
    if not resolved_sheet_id:
        log.error("Fatal: no --sheet-id given and LIVE_COMMENTS_SHEET_ID isn't set.")
        return 1
    resolved_sheet_tab = sheet_tab or config.LIVE_COMMENTS_SHEET_TAB

    resolved_permalink = permalink or config.LIVE_COMMENTS_PERMALINK
    resolved_post_id_arg = post_id or config.LIVE_COMMENTS_POST_ID
    if not resolved_permalink and not resolved_post_id_arg:
        log.error("Fatal: give --permalink or --post-id (or set LIVE_COMMENTS_PERMALINK/LIVE_COMMENTS_POST_ID).")
        return 1

    until = _parse_until(config.LIVE_COMMENTS_UNTIL)
    if until and datetime.now(timezone.utc) >= until:
        log.info("Past the monitoring window (LIVE_COMMENTS_UNTIL=%s) -- nothing to do.", until)
        return 0

    bq_client = bigquery_store.get_client()
    resolved_post_id = resolved_post_id_arg or _resolve_post_id(bq_client, resolved_permalink)

    graph_client = InstagramGraphClient()
    try:
        graph_client.get_account_info()
    except TokenExpiredError as e:
        log.error("Fatal: %s", e)
        return 1

    if not loop_hours:
        _update_once(resolved_post_id, resolved_sheet_id, resolved_sheet_tab, service_account_json)
        return 0

    end = datetime.now(timezone.utc) + timedelta(hours=loop_hours)
    while True:
        if until and datetime.now(timezone.utc) >= until:
            log.info("Past the monitoring window (LIVE_COMMENTS_UNTIL=%s) -- stopping loop.", until)
            break
        _update_once(resolved_post_id, resolved_sheet_id, resolved_sheet_tab, service_account_json)
        if datetime.now(timezone.utc) >= end:
            break
        time.sleep(3600)
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--permalink", help="The post's Instagram URL, e.g. https://www.instagram.com/p/SHORTCODE/")
    parser.add_argument("--post-id", help="The post's Post_ID directly (skips the permalink lookup).")
    parser.add_argument("--sheet-id", help="The target Google Sheet's ID (from its URL).")
    parser.add_argument("--sheet-tab", help='Tab name to write into (default "Comments").')
    parser.add_argument(
        "--loop-hours", type=float, default=None,
        help="Run continuously, updating every hour, for this many hours, then exit. Omit for a "
        "single one-shot update (used by the Cloud Run Job, which Cloud Scheduler already calls hourly).",
    )
    args = parser.parse_args()
    sys.exit(run(
        permalink=args.permalink,
        post_id=args.post_id,
        sheet_id=args.sheet_id,
        sheet_tab=args.sheet_tab,
        loop_hours=args.loop_hours,
    ))
