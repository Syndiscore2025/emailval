import os


# Loaded automatically by gunicorn from the working directory. CLI flags in the
# start command (bind, workers, timeout) still take precedence.
# Threaded workers keep long-lived SSE progress streams from blocking other requests.
worker_class = "gthread"
threads = max(1, int(os.getenv("GUNICORN_THREADS", "8")))
