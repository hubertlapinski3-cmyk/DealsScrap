#!/usr/bin/env python3
"""Download the photo models once, so that the first photo sent to the bot is answered quickly."""

import io
import sys

import _bootstrap  # noqa: F401
from PIL import Image

from miele_monitor.photos import LocalEngine

buf = io.BytesIO()
Image.new("RGB", (320, 320), "white").save(buf, "PNG")
sys.exit(0 if LocalEngine().vector(buf.getvalue()) else 1)
