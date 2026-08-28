"""ITC Guard as a local web application.

Runs on loopback, on the user's own machine. Their purchase register and
GSTR-2B are read where they already are and never sent anywhere.
"""

from .api import create_app

__all__ = ["create_app"]
