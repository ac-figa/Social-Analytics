# Live comments -> Google Sheet (hourly, for a bounded window)

Keeps a Google Sheet updated every hour with the current comments on one
Instagram post -- columns Username, Comment ID, Comment, Timestamp. Built
for watching an active giveaway/contest: open the Sheet any time and see
what's actually there right now, no manual re-export.

This is a separate, temporary job from `syncjob/` (the permanent daily
sync of every account) -- it reuses that job's Instagram credentials, but
has its own Cloud Run Job/Scheduler so it can be torn down independently
once the contest is over.

Do this from the repo root (`~/Social-Analytics`), after `syncjob/README.md`'s
Step 1/2 (Secret Manager APIs enabled, `sync-env-instagram` secret and the
`sync-runner` service account already exist). If you haven't set these in
this terminal session yet:

```bash
export PROJECT_ID=project-6f3dedab-dbda-4261-90d
export REGION=us-central1
export REPO=social-analytics-dashboard
```

## 1. Create a Google service account for Sheets, and share your Sheet with it

This is a one-time setup, separate from anything Meta/Instagram. The
service account is just an identity Google lets a script authenticate
as -- you share your Sheet with its email address exactly like sharing
with a person.

```bash
gcloud services enable sheets.googleapis.com

gcloud iam service-accounts create live-comments-sheets \
  --display-name="Live Comments Sheet Writer"

gcloud iam service-accounts keys create /tmp/live-comments-key.json \
  --iam-account="live-comments-sheets@${PROJECT_ID}.iam.gserviceaccount.com"
```

That second command prints nothing but writes a JSON key file to
`/tmp/live-comments-key.json` -- this is the credential the script signs
in with. Print the service account's email so you can share the Sheet
with it:

```bash
echo "live-comments-sheets@${PROJECT_ID}.iam.gserviceaccount.com"
```

1. Create (or open) the Google Sheet you want to use.
2. Click **Share**, paste that email address, give it **Editor** access.
3. Copy the Sheet's ID out of its URL -- the long string between `/d/`
   and `/edit`, e.g. `docs.google.com/spreadsheets/d/`**`1aBcD...xyz`**`/edit`.

## 2. Try it locally first

In `instagramanalyticspipeline/.env`, add (alongside your existing
`META_ACCESS_TOKEN`/`IG_USER_ID`):

```
GOOGLE_SHEETS_SERVICE_ACCOUNT_JSON=<paste the entire contents of /tmp/live-comments-key.json as one line>
LIVE_COMMENTS_SHEET_ID=<the Sheet ID from Step 1>
LIVE_COMMENTS_SHEET_TAB=Comments
```

Then, from `instagramanalyticspipeline/`:

```bash
python -m src.live_comments_sheet --permalink https://www.instagram.com/p/SHORTCODE/
```

Check the Sheet -- the `Comments` tab (create that tab first if it
doesn't already exist) should now list every current comment. Re-run it
any time to refresh by hand.

## 3. Put the Sheets settings into their own secret

Keep this separate from `sync-env-instagram` (that one's shared with the
permanent daily sync; this one is this contest's own config and gets
deleted when the contest ends):

```bash
cat > /tmp/live-comments.env <<EOF
GOOGLE_SHEETS_SERVICE_ACCOUNT_JSON=$(cat /tmp/live-comments-key.json)
LIVE_COMMENTS_SHEET_ID=<the Sheet ID from Step 1>
LIVE_COMMENTS_SHEET_TAB=Comments
LIVE_COMMENTS_PERMALINK=https://www.instagram.com/p/SHORTCODE/
LIVE_COMMENTS_UNTIL=<ISO date/time to stop, e.g. 2026-12-10T00:00:00>
EOF

gcloud secrets create sync-env-live-comments --data-file=/tmp/live-comments.env

rm /tmp/live-comments-key.json /tmp/live-comments.env
```

`LIVE_COMMENTS_UNTIL` is a safety valve, not the only way to stop this --
once that time passes, every hourly run becomes a no-op (logs a line,
updates nothing) instead of running forever if you forget to delete the
Scheduler job in Step 6.

Grant the sync job's existing service account read access to this new
secret (it already has `secretAccessor` on the others from
`syncjob/README.md`):

```bash
gcloud secrets add-iam-policy-binding sync-env-live-comments \
  --member="serviceAccount:sync-runner@${PROJECT_ID}.iam.gserviceaccount.com" \
  --role="roles/secretmanager.secretAccessor"
```

## 4. Build and push the image

```bash
docker build --platform linux/amd64 --provenance=false -f livecommentsjob/Dockerfile \
  -t "${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO}/live-comments:latest" .

docker push "${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO}/live-comments:latest"
```

## 5. Create the Cloud Run Job

Reuses the same `sync-runner` service account as the daily sync job --
it already has BigQuery + Secret Manager access, and this job only reads
secrets and calls Instagram/Sheets.

```bash
gcloud run jobs create live-comments-sync \
  --image="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO}/live-comments:latest" \
  --region="$REGION" \
  --service-account="sync-runner@${PROJECT_ID}.iam.gserviceaccount.com" \
  --set-env-vars="GCP_PROJECT_ID=${PROJECT_ID}" \
  --max-retries=0 \
  --task-timeout=300 \
  --memory=512Mi
```

Test it by hand first:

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
gcloud secrets delete sync-env-live-comments
```

(`sync-env-instagram` and `sync-runner` stay -- those belong to the
permanent daily sync.)

## Costs

Same free-tier logic as `syncjob/README.md` -- a few seconds of Cloud Run
compute once an hour is typically pennies a month.
