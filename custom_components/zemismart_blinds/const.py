"""Constants for the Zemismart Blinds integration."""

from typing import Final

DOMAIN: Final = "zemismart_blinds"
EVENT_HEARD_PRESS: Final = f"{DOMAIN}_heard_press"

CONF_BRIDGE: Final = "bridge"
CONF_NAME: Final = "name"
CONF_PREFIX: Final = "prefix"
CONF_REMOTE_ID: Final = "remote_id"
CONF_KNOWN_REMOTE: Final = "known_remote"
CONF_CALIBRATION_BUTTON: Final = "calibration_button"
CONF_CALIBRATION_BASE: Final = "calibration_base"
CONF_CALIBRATION_FRAME: Final = "calibration_frame"
CONF_BASE_UP: Final = "base_up"
CONF_BASE_DOWN: Final = "base_down"
CONF_BASE_STOP: Final = "base_stop"
CONF_BASE_TRAILER: Final = "base_trailer"
CONF_CHANNELS: Final = "channels"
CONF_COVERS: Final = "covers"
CONF_COVER_ID: Final = "cover_id"
CONF_TRAVEL_UP: Final = "travel_up"
CONF_TRAVEL_DOWN: Final = "travel_down"
CONF_AREA_ID: Final = "area_id"
CONF_REPEATS: Final = "repeats"
CONF_COALESCE_WINDOW_MS: Final = "coalesce_window_ms"
CONF_AIR_ARBITRATION_MODE: Final = "air_arbitration_mode"

DEFAULT_TRAVEL_UP: Final = 15.0
DEFAULT_TRAVEL_DOWN: Final = 15.0
# Three scheduler-level dispatches x the embedded Portisch repeat of 8 puts 24
# OEM-grade frame repetitions on air across three time-diverse ~609 ms windows.
# Two proved insufficient against cross-bridge collisions (missed blinds during
# the 2026-07-20 evening scenes): repeats within one train fall inside the same
# contention window, so only additional time-diverse windows buy reliability.
# Higher values date from before firmware v1.2.0 paced dispatch by airtime
# (most extra repeats then corrupted in the EFM8BB1's UART ring); now every
# repeat transmits, so they only occupy air and delay queued fail-safe STOPs.
DEFAULT_REPEATS: Final = 3
DEFAULT_COALESCE_WINDOW_MS: Final = 150
DEFAULT_SNIFF_WINDOW_SECONDS: Final = 30
MAX_SNIFF_WINDOW_SECONDS: Final = 60

# Travel-time capture. The arming deadline is how long we wait to hear any
# direction press at all; the run deadline is how long a started run may take
# to reach its STOP. Split because they are two different user situations --
# nothing heard versus a run that never finished -- and each gets its own
# failure copy. The run deadline also bounds the largest measurable value,
# which must stay inside MAX_TRAVEL_SECONDS. The arming deadline is short:
# the user is standing at the shade pressing buttons, so if nothing matched
# within half a minute nothing will, and the timeout screen (which can name
# what WAS heard) is more useful than more spinning.
TRAVEL_ARM_TIMEOUT_SECONDS: Final = 30.0
TRAVEL_RUN_TIMEOUT_SECONDS: Final = 300.0
# The firmware's start_sniff takes the LATER of its current and candidate
# deadlines, so re-publishing extends the bounded window instead of restarting
# it. That is the only way to measure a run longer than the command contract's
# 60-second cap.
TRAVEL_REARM_INTERVAL_SECONDS: Final = 15.0
# One press puts 8 embedded OEM frames on air across ~609 ms and a bridge hears
# an unreliable subset of them. Matches state_sync's physical-press debounce.
TRAVEL_BURST_WINDOW_SECONDS: Final = 1.5
MIN_MEASURED_SECONDS: Final = 1.0
FULL_TRAVEL_MARGIN_SECONDS: Final = 1.0
POSITION_UPDATE_INTERVAL_SECONDS: Final = 0.25

# Fixed topic contract shared with the ESPHome RF433 MQTT bridge firmware.
# Existing availability/info/status/tx topics remain unchanged. The domain
# continuously consumes opt-in, non-retained QoS-1 captures from
# rf433/<bridge>/rx as JSON {"frame":"AAB1…55","t":<uint millis>,"boot":<uint>}.
# During guided Learn, the controller starts a bounded capture by publishing
# exactly
# {"action":"sniff","seconds":<0..60>} to rf433/<bridge>/cmd at QoS 1,
# non-retained; seconds=0 cancels the active sniff. Both sides must keep this
# onboarding command contract identical.
MQTT_ROOT: Final = "rf433"
MQTT_AVAILABILITY_TOPIC: Final = f"{MQTT_ROOT}/+/availability"
MQTT_INFO_TOPIC: Final = f"{MQTT_ROOT}/+/info"
MQTT_STATUS_TOPIC: Final = f"{MQTT_ROOT}/+/status"
MQTT_RX_TOPIC: Final = f"{MQTT_ROOT}/+/rx"
MQTT_CMD_TEMPLATE: Final = f"{MQTT_ROOT}/{{bridge}}/cmd"

MQTT_CMD_ACTION_SNIFF: Final = "sniff"
MQTT_CMD_FIELD_ACTION: Final = "action"
MQTT_CMD_FIELD_SECONDS: Final = "seconds"
MQTT_RX_FIELD_FRAME: Final = "frame"
MQTT_RX_FIELD_T: Final = "t"
MQTT_RX_FIELD_BOOT: Final = "boot"

SERVICE_SEND_RAW: Final = "send_raw"
SERVICE_NEW_VIRTUAL_REMOTE: Final = "new_virtual_remote"
SERVICE_REANCHOR: Final = "reanchor"
SERVICE_RESET_COMMAND_EVIDENCE: Final = "reset_command_evidence"

ATTR_BRIDGE: Final = "bridge"
ATTR_RAW: Final = "raw"
ATTR_REPEATS: Final = "repeats"
ATTR_ENDPOINT: Final = "endpoint"

# reanchor drives a cover to one hard endpoint; the motor's own limit switch is
# the physical reference the outcome-based anchor logic re-verifies against.
ENDPOINT_OPEN: Final = "open"
ENDPOINT_CLOSE: Final = "close"

MANUAL_REMOTE: Final = "manual"
VIRTUAL_REMOTE: Final = "virtual"
