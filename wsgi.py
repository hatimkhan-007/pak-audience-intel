"""WSGI entry point for production servers:  gunicorn wsgi:app"""

from campaign_engine.webapp import create_app

app = create_app()
