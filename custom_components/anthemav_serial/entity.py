"""Base class shared by every Anthem entity."""
from __future__ import annotations

from homeassistant.helpers.entity import Entity


class AnthemEntity(Entity):
    """State is pushed by the device (local_push), so nothing polls.

    Without should_poll = False, Home Assistant rewrites every entity's state
    every 30 s, even though no entity has an update method.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True
