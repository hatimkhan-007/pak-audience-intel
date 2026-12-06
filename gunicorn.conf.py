"""Gunicorn settings (override with environment variables on the host)."""

import os

bind = f"0.0.0.0:{os.environ.get('PORT', '8000')}"
workers = int(os.environ.get("WEB_CONCURRENCY", "2"))
threads = int(os.environ.get("GUNICORN_THREADS", "2"))
timeout = int(os.environ.get("GUNICORN_TIMEOUT", "120"))  # imports and benchmarks can take a while
accesslog = "-"
errorlog = "-"
forwarded_allow_ips = "*"  # the platform's load balancer terminates TLS; the app trusts TRUSTED_PROXY_HOPS of X-Forwarded-*
