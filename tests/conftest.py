"""Gemeinsame Fixtures."""
from __future__ import annotations

import pytest


@pytest.fixture
def pre_v4_styles(monkeypatch):
    """Register wie vor dem 30.11.2026 (v2 + v3 erzeugbar, v4 nicht): die Tests der Stil-/Ersatzlogik bleiben
    so unverändert gültig. v4-Verhalten steht in test_infotafel.py."""
    from shorts.styles.countdown import Countdown
    from shorts.styles.hook_tafel import HookTafel
    from shorts.styles.infotafel import InfoTafel
    from shorts.styles.merkliste import Merkliste
    monkeypatch.setattr(HookTafel, "creatable", True)
    monkeypatch.setattr(Merkliste, "creatable", True)
    monkeypatch.setattr(InfoTafel, "creatable", False)
    monkeypatch.setattr(Countdown, "creatable", False)
