# MailGuard watchdog — standard library only. The source is baked into the image
# so the running container does not depend on the project directory.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

COPY watchdog.py /usr/local/bin/watchdog.py

CMD ["python3", "/usr/local/bin/watchdog.py"]
