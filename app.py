"""Vercel ASGI entry point; no polling or startup migrations."""
from orders_sender.api import create_app
from django_project.asgi import application as django_app
from django.conf import settings as django_settings
from starlette.staticfiles import StaticFiles

app = create_app()
# Keep static responses ASGI-native; Django's FileResponse is synchronous.
app.mount("/static", StaticFiles(directory=django_settings.STATIC_ROOT, check_dir=False), name="static")
# Existing bot HTTP routes have priority; Django handles /admin/ and /api/v1/.
app.mount("/", django_app)
