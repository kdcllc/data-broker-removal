"""The owner's web UI (``dbr web``). Needs the ``web`` extra: ``uv sync --extra web``.

It never sends, searches, opens links or changes the send gate. Owner-only behind
Entra sign-in on Azure Container Apps, or loopback-only locally.
"""

from dbr.web.settings import AuthMode, WebSettings, WebSettingsError

__all__ = ["AuthMode", "WebSettings", "WebSettingsError", "create_app"]


def create_app(*args, **kwargs):  # lazy, so `import dbr.web` needs no FastAPI
    from dbr.web.app import create_app as _create_app

    return _create_app(*args, **kwargs)
