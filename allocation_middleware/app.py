"""Application factory compatibility module."""

from .http_server import create_server

app = create_server
application = create_server

__all__ = ["create_server", "app", "application"]
