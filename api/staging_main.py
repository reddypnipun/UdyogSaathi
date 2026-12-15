"""Staging-only entry point. The normal image has no release marker and cannot use it."""

from api.main import app
from api.staging_activation import staging_lifespan

app.router.lifespan_context = staging_lifespan
