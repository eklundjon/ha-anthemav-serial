"""Tests for helpers in const.py."""
from __future__ import annotations

import pytest

from custom_components.anthemav_serial.const import (
    cmd_hp_balance,
    cmd_volume,
    is_identity,
    parse_identity,
)


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("AVM 50v v3.09 Aug 21 2012-12:07:09", ("AVM 50v", "v3.09")),
        # A status reply run into the identity line (seen on a live AVM 50v).
        ("P1A7AVM 50v v3.09 Aug 21 2012-12:07:09", ("AVM 50v", "v3.09")),
        # Junk that itself looks like a family name ("D2") is still cut.
        ("P1D2AVM 50v v3.09 Aug 21 2012-12:07:09", ("AVM 50v", "v3.09")),
        ("P1DS2D2v v1.50 Jan 01 2010-00:00:00", ("D2v", "v1.50")),
        # The 3D editions keep their suffix, junk or not.
        ("P1A7D2v 3D v1.50 Jan 01 2010-00:00:00", ("D2v 3D", "v1.50")),
        ("AVM 50v 3D v3.09 Aug 21 2012-12:07:09", ("AVM 50v 3D", "v3.09")),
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


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        # Values that round to zero from below format as +0, not -0.
        (cmd_volume(1, -0.2), "P1VM+0.0"),
        (cmd_volume(2, -0.5), "P2V+0.00"),
        (cmd_hp_balance(-0.2), "HL+0.00"),
        # Main moves in 0.5 dB, zones 2/3 in 1.25 dB.
        (cmd_volume(1, -35.3), "P1VM-35.5"),
        (cmd_volume(2, -20.4), "P2V-20.00"),
    ],
)
def test_level_commands_round_to_the_step(command, expected):
    assert command == expected
