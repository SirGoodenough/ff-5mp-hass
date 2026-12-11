"""Button platform for FlashForge integration."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
import logging
from pathlib import Path
import tempfile
from typing import Any

from flashforge import FlashForgeClient
from flashforge.models.responses import Creator5UploadParams

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import FlashForgeDataUpdateCoordinator
from .upload import BUSY_STATES
from .util import build_device_info

_LOGGER = logging.getLogger(__name__)

# Screen tools are 1-4. The firmware's gcode tools are T0-T3, so screen tool 1
# is T0.
TOOL_COUNT = 4
RELEASE_TEMP_C = 200
# The Creator 5 docks the mounted head once that nozzle has cooled to this
# temperature, then sends the carriage home. Confirmed on a Creator 5 from a
# normal print finish. Ending the job while the nozzle is still hot skips it.
DOCK_TEMP_C = 120
# Two short moves stay under Klipper's usual single-extrude limit. 80 mm pulls
# the tip back through a direct-drive hotend and past the drive gears, which
# is what lets the spool turn freely. It does not empty the tube to the spool.
RETRACT_SEGMENT_MM = 40
RETRACT_SEGMENTS = 2
RETRACT_FEED_MM_MIN = 300


def _extruder_sensor(index: int) -> str:
    """Klipper heater name for gcode tool ``index`` (T0 is ``extruder``)."""
    if index == 0:
        return "extruder"
    return f"extruder{index}"


def release_tool_gcode(tool_number: int) -> str:
    """G-code that unloads one Creator 5 tool and lets the printer dock it.

    ``tool_number`` is the screen number, 1-4. The Creator 5 HTTP API can set a
    nozzle temperature, but it has no tool-select and no extrude command, so
    the move has to be a short job.

    Selecting ``T0`` at the end does not dock the head. On a real Creator 5,
    Release tool 1 heated, retracted, turned the heater off, and then sat there
    with the head still out, because the job finished while the nozzle was
    still near 200 °C. A normal finish waits until that nozzle is at 120 °C.
    The printer then puts the head in its dock and sends the carriage home.
    ``M109`` does not wait while a nozzle is cooling, so the wait is
    ``TEMPERATURE_WAIT``. The ``;end_gcode`` block is the one FlashForge's own
    slicer profile ends a print with.
    """
    if tool_number < 1 or tool_number > TOOL_COUNT:
        raise ValueError(f"tool_number must be 1-{TOOL_COUNT}")
    index = tool_number - 1
    retracts = "\n".join(
        f"G1 E-{RETRACT_SEGMENT_MM} F{RETRACT_FEED_MM_MIN}" for _ in range(RETRACT_SEGMENTS)
    )
    return (
        f"; Release the spool on screen tool {tool_number} (gcode T{index}).\n"
        "G91\n"
        "G1 Z10 F600\n"
        "G90\n"
        "M83\n"
        f"T{index}\n"
        f"M109 S{RELEASE_TEMP_C} T{index}\n"
        f"{retracts}\n"
        f"M104 S0 T{index}\n"
        f"TEMPERATURE_WAIT SENSOR={_extruder_sensor(index)} MAXIMUM={DOCK_TEMP_C}\n"
        ";end_gcode\n"
        "G1 X150 Y150 F12000\n"
    )


def _is_creator5(client: FlashForgeClient) -> bool:
    return bool(getattr(client, "is_creator5", False) or getattr(client, "is_creator5_pro", False))


@dataclass
class FlashForgeButtonEntityDescription(ButtonEntityDescription):
    """Describes FlashForge button entity."""

    press_fn: Callable[[FlashForgeClient], Any] | None = None
    # Screen tool number (1-4) for a Creator 5 spool-release button.
    tool_number: int | None = None
    supported_fn: Callable[[FlashForgeClient], bool] | None = None


BUTTONS: tuple[FlashForgeButtonEntityDescription, ...] = (
    FlashForgeButtonEntityDescription(
        key="pause_print",
        translation_key="pause_print",
        icon="mdi:pause",
        press_fn=lambda client: client.job_control.pause_print_job(),
    ),
    FlashForgeButtonEntityDescription(
        key="resume_print",
        translation_key="resume_print",
        icon="mdi:play",
        press_fn=lambda client: client.job_control.resume_print_job(),
    ),
    FlashForgeButtonEntityDescription(
        key="cancel_print",
        translation_key="cancel_print",
        icon="mdi:stop",
        press_fn=lambda client: client.job_control.cancel_print_job(),
    ),
    FlashForgeButtonEntityDescription(
        key="clear_status",
        translation_key="clear_status",
        icon="mdi:notification-clear-all",
        press_fn=lambda client: client.job_control.clear_platform(),
    ),
    *(
        FlashForgeButtonEntityDescription(
            key=f"release_tool_{tool}",
            translation_key=f"release_tool_{tool}",
            icon="mdi:eject",
            tool_number=tool,
            # The move is a gcode job. The 5M and AD5X have one extruder, and
            # their firmware does not run this tool-changer sequence.
            supported_fn=_is_creator5,
        )
        for tool in range(1, TOOL_COUNT + 1)
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up FlashForge buttons from a config entry."""
    coordinator: FlashForgeDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id][
        "coordinator"
    ]
    client: FlashForgeClient = hass.data[DOMAIN][entry.entry_id]["client"]
    printer_name: str = hass.data[DOMAIN][entry.entry_id]["name"]

    entities = [
        FlashForgeButton(coordinator, client, description, printer_name, entry.entry_id)
        for description in BUTTONS
        if description.supported_fn is None or description.supported_fn(client)
    ]

    async_add_entities(entities)


class FlashForgeButton(CoordinatorEntity[FlashForgeDataUpdateCoordinator], ButtonEntity):
    """Representation of a FlashForge button."""

    entity_description: FlashForgeButtonEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: FlashForgeDataUpdateCoordinator,
        client: FlashForgeClient,
        description: FlashForgeButtonEntityDescription,
        printer_name: str,
        entry_id: str,
    ) -> None:
        """Initialize the button."""
        super().__init__(coordinator)
        self.entity_description = description
        self._client = client
        self._attr_unique_id = f"{entry_id}_{description.key}"
        self._attr_device_info = build_device_info(coordinator, printer_name, entry_id)

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return self.coordinator.last_update_success and self.coordinator.data is not None

    async def async_press(self) -> None:
        """Handle the button press."""
        try:
            if self.entity_description.tool_number is not None:
                await self._release_tool(self.entity_description.tool_number)
            elif self.entity_description.press_fn:
                await self.entity_description.press_fn(self._client)
            await self.coordinator.async_request_refresh()
        except HomeAssistantError:
            raise
        except Exception as err:
            _LOGGER.error("Error pressing button %s: %s", self.entity_description.key, err)
            raise HomeAssistantError(
                f"Could not run {self.entity_description.key.replace('_', ' ')}."
            ) from err

    def _require_idle(self) -> None:
        """Refuse while a job is already using the machine."""
        data = self.coordinator.data
        state = getattr(getattr(data, "machine_state", None), "value", None)
        if state in BUSY_STATES:
            raise ServiceValidationError(f"The printer is {state}. Wait until it is idle.")

    async def _release_tool(self, tool_number: int) -> None:
        """Pick up one tool, heat it, back the filament out, then wait to dock."""
        self._require_idle()
        gcode = release_tool_gcode(tool_number)
        directory = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="ff-release-"))
        path = directory / f"ha-release-tool-{tool_number}.gcode"
        try:
            await asyncio.to_thread(path.write_text, gcode, "utf-8")
            started = await self._client.job_control.upload_file_creator5(
                Creator5UploadParams(
                    file_path=str(path),
                    start_print=True,
                    leveling_before_print=False,
                    use_matl_station=False,
                    gcode_tool_cnt=1,
                )
            )
        finally:
            await asyncio.to_thread(path.unlink, missing_ok=True)
            await asyncio.to_thread(directory.rmdir)
        if not started:
            raise HomeAssistantError(
                f"The printer did not start the tool {tool_number} release."
            )
