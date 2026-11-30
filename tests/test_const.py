"""Tests for helpers in const.py."""
from __future__ import annotations

import pytest

from custom_components.anthemav_serial.const import is_identity, parse_identity


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("AVM 50v v3.09 Aug 21 2012-12:07:09", ("AVM 50v", "v3.09")),
        # A status reply run into the identity line (seen on a live AVM 50v).
        ("P1A7AVM 50v v3.09 Aug 21 2012-12:07:09", ("AVM 50v", "v3.09")),
        # Junk that itself looks like a family name ("D2") is still cut.
        ("P1D2AVM 50v v3.09 Aug 21 2012-12:07:09", ("AVM 50v", "v3.09")),
        ("P1DS2D2v v1.50 Jan 01 2010-00:00:00", ("D2v", "v1.50")),
        # A blank before the family name means a real prefix: keep it.
        ("Anthem AVM 50v v3.09 Aug 21 2012-12:07:09", ("Anthem AVM 50v", "v3.09")),
        # Unknown families pass through as sent.
        ("Something 9 v1.0 Jan 01 2010-00:00:00", ("Something 9", "v1.0")),
        ("P1A7", None),
        ("Main Off", None),
    ],
)
def test_parse_identity(reply, expected):
    assert parse_identity(reply) == expected
    assert is_identity(reply) is (expected is not None)
