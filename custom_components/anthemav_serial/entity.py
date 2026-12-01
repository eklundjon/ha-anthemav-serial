"""Base class shared by every Anthem entity."""
from __future__ import annotations

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import Entity

from .client import CONNECTION_ERRORS, AnthemClient
from .const import DOMAIN


class AnthemEntity(Entity):
    """State is pushed by the device (local_push), so nothing polls.

    Without should_poll = False, Home Assistant rewrites every entity's state
    every 30 s, even though no entity has an update method.
    """

    _attr_should_poll = False
    _attr_has_entity_name = True

    _client: AnthemClient

    async def _async_send(self, command: str) -> None:
        """Send a command for a user action. A lost connection fails the
        action with a message, rather than surfacing as a raw OSError."""
        try:
            await self._client.send(command)
        except CONNECTION_ERRORS as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="not_sent"
            ) from err
