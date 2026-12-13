"""The font and palette the user chose in Wealthfolio (Settings → Appearance), so the UI shows the same ones.

Read from ``GET /settings`` when the connection is saved and once per run, kept in ``meta``
``wealthfolio:appearance``. Only Wealthfolio's three font classes count; anything else, a Wealthfolio
without the endpoint or nothing read yet is ``mono`` - Wealthfolio's own default (theme Classic).
The palette ids are Wealthfolio's curated themes (#25); anything unknown or not read yet is ``classic``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from . import meta_keys

FONTS = {"font-mono": "mono", "font-sans": "sans", "font-serif": "serif"}
DEFAULT = "mono"
PALETTES = {"signature", "classic", "ember", "cupertino", "newspaper", "cyber", "terminal", "poster"}
PALETTE_DEFAULT = "classic"
KEY = meta_keys.WEALTHFOLIO_APPEARANCE()


def refresh(state, wf) -> str:
    """Reads the font and palette from Wealthfolio and stores them; a failing request raises (the caller logs it)."""
    settings = wf.settings() or {}
    font = FONTS.get(str(settings.get("font")), DEFAULT)
    palette = str(settings.get("themeId"))
    palette = palette if palette in PALETTES else PALETTE_DEFAULT
    state.set_meta(KEY, json.dumps({"font": font, "palette": palette, "at": datetime.now(UTC).isoformat()}))
    return font


def _stored(state) -> dict:
    try:
        value = json.loads(state.meta(KEY) or "{}")
    except (ValueError, AttributeError):
        return {}
    return value if isinstance(value, dict) else {}


def font(state) -> str:
    """The stored font: ``mono``, ``sans`` or ``serif``."""
    value = _stored(state).get("font")
    return value if isinstance(value, str) and value in FONTS.values() else DEFAULT


def palette(state) -> str:
    """The stored palette: one of ``PALETTES`` (``classic`` until Wealthfolio's was read)."""
    value = _stored(state).get("palette")
    return value if isinstance(value, str) and value in PALETTES else PALETTE_DEFAULT
