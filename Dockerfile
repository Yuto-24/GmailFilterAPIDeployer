FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt \
    && groupadd --gid 1000 app \
    && useradd --uid 1000 --gid app --no-create-home app

COPY gmail_filter_deployer.py /app/gmail_filter_deployer.py
COPY gmail_filter_deferred.py /app/gmail_filter_deferred.py
COPY gmail_message_reclassifier.py /app/gmail_message_reclassifier.py
COPY scripts/weekly_audit.py /app/scripts/weekly_audit.py
COPY scripts/live_weekly_audit.py /app/scripts/live_weekly_audit.py
COPY scripts/audit_proposals.py scripts/audit_schedule.py scripts/audit_worker.py /app/scripts/
# File mount points make Docker reject a directory passed as a worker input.
RUN mkdir -p /input /settings /run/secrets \
    && touch /input/message_token.json /input/run_plan.json /input/master.xml \
             /settings/schedule.json /run/secrets/slack_bot_token
USER app

ENTRYPOINT ["python", "/app/gmail_filter_deployer.py"]
CMD ["--help"]
