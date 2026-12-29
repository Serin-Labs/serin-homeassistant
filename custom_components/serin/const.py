"""Constants of the Serin integration."""

import logging
from datetime import timedelta
from typing import Final

DOMAIN: Final = "serin"
LOGGER = logging.getLogger(__package__)

CONF_FOLLOW_POLLING: Final = "follow_detailed_polling"
CONF_MANAGED_READINGS: Final = "managed_readings"

#: Every Serin controller serves the Common API on TCP port 80 (contract section 2).
DEFAULT_PORT: Final = 80

#: The longest wait for the stream's first replay and static read at setup.
READY_TIMEOUT: Final = 30.0

#: The longest wait for a zone's mode reading to follow a mode command before a
#: setpoint is sent in the new mode (the contract orders neither, 9.4).
MODE_FOLLOW_TIMEOUT: Final = 5.0

#: How long the entities keep the state they held after the stream ends, while
#: the library attaches again; the contract allows at most 10 seconds (9.10).
#: The time counts from the first loss.
STREAM_LOSS_GRACE: Final = 10.0

#: How often the controller's health is read while an entity shows it; the
#: contract asks for no more than once a minute (6.1).
HEALTH_INTERVAL: Final = timedelta(seconds=60)

MANUFACTURER: Final = "Serin Labs"
