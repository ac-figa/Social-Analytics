# Build context is the repo root (not this directory) -- this job only
# needs instagramanalyticspipeline/ alongside it, same reasoning as
# syncjob/Dockerfile:
#   docker build --platform linux/amd64 --provenance=false -f livecommentsjob/Dockerfile -t live-comments .
FROM python:3.12-slim

WORKDIR /app

COPY livecommentsjob/requirements.txt livecommentsjob/requirements.txt
COPY instagramanalyticspipeline/requirements.txt instagramanalyticspipeline/requirements.txt
RUN pip install --no-cache-dir \
    -r livecommentsjob/requirements.txt \
    -r instagramanalyticspipeline/requirements.txt

COPY livecommentsjob/ livecommentsjob/
COPY instagramanalyticspipeline/ instagramanalyticspipeline/

# Cloud Run Jobs runs this to completion once per execution, triggered
# hourly by Cloud Scheduler -- credentials are fetched from Secret
# Manager at the top of main() itself, not baked in here.
CMD ["python", "livecommentsjob/main.py"]
