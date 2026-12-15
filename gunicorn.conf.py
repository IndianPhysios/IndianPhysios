# Gunicorn reads this file automatically, so Render's start command does not need to change.
# The app mostly waits on the database, which is far away, so threads let one process serve
# several visitors at once. One process keeps memory low on the 512 MB plan and keeps the
# in-memory rate limits in one place.
import os

workers = int(os.environ.get("WEB_CONCURRENCY", "1"))
worker_class = "gthread"
threads = int(os.environ.get("GUNICORN_THREADS", "8"))
timeout = 60
keepalive = 5
