# Live comments -> Google Sheet (hourly, for a bounded window)

Keeps a Google Sheet updated every hour with the current comments on one
Instagram post -- columns Username, Comment ID, Comment, Timestamp. Built
for watching an active giveaway/contest: open the Sheet any time and see
what's actually there right now, no manual re-export.

This is a separate, temporary job from `syncjob/` (the permanent daily
sync of every account) -- it reuses that job's Instagram credentials, but
has its own Cloud Run Job/Scheduler so it can be torn down independently
once the contest is over.

No downloadable service-account key is used anywhere in this -- this
project has `iam.disableServiceAccountKeyCreation` set (confirmed live
trying to create one), which is a sensible org policy, not something to
work around. Instead, Sheets auth uses Application Default Credentials:
your own `gcloud` login locally, and the Cloud Run Job's own attached
service account once deployed. Whichever identity is calling just needs
to be **shared on the target Sheet as an Editor** -- exactly like sharing
with a person, just by a different kind of email address.

Do this from the repo root (`~/Social-Analytics`), after `syncjob/README.md`'s
Step 1/2 (Secret Manager APIs enabled, `sync-env-instagram` secret and the
`sync-runner` service account already exist). If you haven't set these in
this terminal session yet:

```bash
export PROJECT_ID=project-6f3dedab-dbda-4261-90d
export REGION=us-central1
export REPO=social-analytics-dashboard
```

## 1. Enable the Sheets API

```bash
gcloud services enable sheets.googleapis.com
```

(If you already tried creating a service-account key for this and hit
`FAILED_PRECONDITION: Key creation is not allowed on this service account`
-- that's expected and fine, this setup doesn't need one. If you created
the `live-comments-sheets` service account already, you can leave it
unused or delete it: `gcloud iam service-accounts delete live-comments-sheets@${PROJECT_ID}.iam.gserviceaccount.com`.)

## 2. Share your Sheet with the two identities that will write to it

1. Create (or open) the Google Sheet you want to use, and add a tab
   named `Comments` (or whatever you'll set `LIVE_COMMENTS_SHEET_TAB` to).
2. Copy the Sheet's ID out of its URL -- the long string between `/d/`
   and `/edit`, e.g. `docs.google.com/spreadsheets/d/`**`1aBcD...xyz`**`/edit`.
3. Click **Share** and give **Editor** access to:
   - **Your own Google account** (likely already has it, if you own the
     Sheet) -- this is what local testing in Step 3 runs as.
   - **`sync-runner@project-6f3dedab-dbda-4261-90d.iam.gserviceaccount.com`**
     -- this is what the Cloud Run Job runs as once deployed (Step 5).

## 3. Try it locally first

Make sure your local `gcloud` login can mint Sheets-scoped tokens (a
plain `gcloud auth login` only grants Cloud Platform scopes by default):

```bash
gcloud auth application-default login \
  --scopes=openid,https://www.googleapis.com/auth/userinfo.email,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/spreadsheets
```

In `instagramanalyticspipeline/.env`, add (alongside your existing
`META_ACCESS_TOKEN`/`IG_USER_ID`):

```
LIVE_COMMENTS_SHEET_ID=<the Sheet ID from Step 2>
LIVE_COMMENTS_SHEET_TAB=Comments
```

Then, from `instagramanalyticspipeline/`:

```bash
python -m src.live_comments_sheet --permalink https://www.instagram.com/p/SHORTCODE/
```

Check the Sheet -- the `Comments` tab should now list every current
comment. Re-run it any time to refresh by hand.

## 4. Decide which post and how long to watch it

You'll need:
- The post's permalink (or run with `--post-id` instead).
- An end time for `LIVE_COMMENTS_UNTIL` (ISO format, e.g.
  `2026-12-10T00:00:00`) -- once this passes, every hourly run becomes a
  no-op (logs a line, updates nothing) instead of running forever if you
  forget to delete the Scheduler job in Step 6.

## 5. Build, push, and create the Cloud Run Job

```bash
docker build --platform linux/amd64 --provenance=false -f livecommentsjob/Dockerfile \
  -t "${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO}/live-comments:latest" .

docker push "${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO}/live-comments:latest"

gcloud run jobs create live-comments-sync \
  --image="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO}/live-comments:latest" \
  --region="$REGION" \
  --service-account="sync-runner@${PROJECT_ID}.iam.gserviceaccount.com" \
  --set-env-vars="GCP_PROJECT_ID=${PROJECT_ID},LIVE_COMMENTS_SHEET_ID=<the Sheet ID from Step 2>,LIVE_COMMENTS_SHEET_TAB=Comments,LIVE_COMMENTS_PERMALINK=<the post's permalink>,LIVE_COMMENTS_UNTIL=<the end time from Step 4>" \
  --max-retries=0 \
  --task-timeout=300 \
  --memory=512Mi
```

This reuses the same `sync-runner` service account as the daily sync job
-- it already has Secret Manager access for `sync-env-instagram`, and
Step 2 already gave it Editor on the Sheet.

Test it by hand before scheduling anything:

```bash
gcloud run jobs execute live-comments-sync --region="$REGION"
```

## 6. Schedule it hourly

```bash
gcloud run jobs add-iam-policy-binding live-comments-sync \
  --region="$REGION" \
  --member="serviceAccount:sync-runner@${PROJECT_ID}.iam.gserviceaccount.com" \
  --role="roles/run.invoker"

gcloud scheduler jobs create http live-comments-sync-hourly \
  --location="$REGION" \
  --schedule="0 * * * *" \
  --uri="https://${REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${PROJECT_ID}/jobs/live-comments-sync:run" \
  --http-method=POST \
  --oauth-service-account-email="sync-runner@${PROJECT_ID}.iam.gserviceaccount.com"
```

The Sheet now refreshes every hour on its own, no laptop required.

## Tearing it down once the contest is over

```bash
gcloud scheduler jobs delete live-comments-sync-hourly --location="$REGION"
gcloud run jobs delete live-comments-sync --region="$REGION"
```

(`sync-env-instagram` and `sync-runner` stay -- those belong to the
permanent daily sync.)

## Costs

Same free-tier logic as `syncjob/README.md` -- a few seconds of Cloud Run
compute once an hour is typically pennies a month.
