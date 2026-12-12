"""Creator 5 spool-release buttons."""

import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

project_root = Path(__file__).parent.parent.parent
sys.path.insert(0, str(project_root))

from tests.ha_mocks import mock_homeassistant

mock_homeassistant()

from homeassistant.exceptions import ServiceValidationError

from custom_components.flashforge_test.button import (
    AFTER_EXTRACT_S,
    RELEASE_TEMP_C,
    RETRACT_FEED_MM_MIN,
    RETRACT_SEGMENT_MM,
    RETRACT_SEGMENTS,
    TOOL_COUNT,
    release_tool_gcode,
)
from custom_components.flashforge_test.button import async_setup_entry as button_setup
from custom_components.flashforge_test.const import DOMAIN
from flashforge.models.responses import Creator5UploadParams


def test_release_gcode_matches_a_sliced_single_filament_file():
    """Tool 2 is gcode T1 and Orca filament 2, and the file ends like a slice."""
    gcode = release_tool_gcode(2)
    assert "; filament: 2\n" in gcode
    assert f"T1\nM109 S{RELEASE_TEMP_C} T1\n" in gcode
    assert gcode.count(f"G1 E-{RETRACT_SEGMENT_MM} F{RETRACT_FEED_MM_MIN}") == RETRACT_SEGMENTS
    assert gcode.endswith(";end_gcode\n; EXECUTABLE_BLOCK_END\n")
    assert "X150 Y150" not in gcode
    assert "\nT0\n" not in gcode
    assert "TEMPERATURE_WAIT" not in gcode
    assert "M104 S0" not in gcode
    # 80 mm at 300 mm/min is 16 s. Keep at least 5 s after that before cancelling.
    assert AFTER_EXTRACT_S >= (RETRACT_SEGMENT_MM * RETRACT_SEGMENTS) / (RETRACT_FEED_MM_MIN / 60) + 5


def test_release_gcode_tool_1_names_filament_1():
    """Screen tool 1 is the same filament a one-tool Orca file calls filament 1."""
    gcode = release_tool_gcode(1)
    assert "; filament: 1\n" in gcode
    assert "\nT0\n" in gcode


def test_release_gcode_rejects_a_tool_outside_1_to_4():
    with pytest.raises(ValueError):
        release_tool_gcode(0)
    with pytest.raises(ValueError):
        release_tool_gcode(5)


def _setup(client):
    hass = Mock()
    entry = Mock()
    entry.entry_id = "entry-1"
    coordinator = Mock()
    coordinator.data = Mock()
    coordinator.data.machine_state = Mock(value="ready")
    coordinator.last_update_success = True
    coordinator.device_model = "Creator 5"
    coordinator.serial_number = "SN"
    coordinator.firmware_version = "1.9.4"
    hass.data = {
        DOMAIN: {
            entry.entry_id: {
                "coordinator": coordinator,
                "client": client,
                "name": "Printer",
            }
        }
    }
    added = []
    return hass, entry, coordinator, added


@pytest.mark.unit
@pytest.mark.asyncio
async def test_release_buttons_are_created_only_on_the_creator_5():
    adventurer = Mock(is_creator5=False, is_creator5_pro=False)
    hass, entry, _coordinator, added = _setup(adventurer)
    await button_setup(hass, entry, added.extend)
    assert [entity.entity_description.key for entity in added] == [
        "pause_print",
        "resume_print",
        "cancel_print",
        "clear_status",
    ]

    creator = Mock(is_creator5=True, is_creator5_pro=False)
    hass, entry, _coordinator, added = _setup(creator)
    await button_setup(hass, entry, added.extend)
    assert [entity.entity_description.key for entity in added].count("release_tool_1") == 1
    assert sum(key.startswith("release_tool_") for key in (
        entity.entity_description.key for entity in added
    )) == TOOL_COUNT


@pytest.mark.unit
@pytest.mark.asyncio
async def test_release_press_uploads_the_job_when_idle(tmp_path, monkeypatch):
    client = Mock(is_creator5_pro=True, is_creator5=False)
    client.job_control.upload_file_creator5 = AsyncMock(return_value=True)
    hass, entry, coordinator, added = _setup(client)
    coordinator.async_request_refresh = AsyncMock()
    job_dir = tmp_path / "release"

    def _mkdtemp(prefix=""):
        job_dir.mkdir()
        return str(job_dir)

    monkeypatch.setattr(
        "custom_components.flashforge_test.button.tempfile.mkdtemp",
        _mkdtemp,
    )
    await button_setup(hass, entry, added.extend)
    button = next(entity for entity in added if entity.entity_description.key == "release_tool_3")
    button.hass = hass

    await button.async_press()

    hass.async_create_task.assert_called_once()
    hass.async_create_task.call_args.args[0].close()

    client.job_control.upload_file_creator5.assert_awaited_once()
    params = client.job_control.upload_file_creator5.await_args.args[0]
    assert isinstance(params, Creator5UploadParams)
    assert params.start_print is True
    assert params.leveling_before_print is False
    assert params.use_matl_station is False
    assert params.gcode_tool_cnt == 1
    assert params.file_path.endswith("ha-release-tool-3.gcode")
    assert not Path(params.file_path).exists()
    coordinator.async_request_refresh.assert_awaited_once()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_release_press_refuses_while_printing():
    client = Mock(is_creator5=True, is_creator5_pro=False)
    client.job_control.upload_file_creator5 = AsyncMock(return_value=True)
    hass, entry, coordinator, added = _setup(client)
    coordinator.data.machine_state.value = "printing"
    coordinator.async_request_refresh = AsyncMock()
    await button_setup(hass, entry, added.extend)
    button = next(entity for entity in added if entity.entity_description.tool_number == 1)

    with pytest.raises(ServiceValidationError, match="printing"):
        await button.async_press()

    client.job_control.upload_file_creator5.assert_not_awaited()


@pytest.mark.unit
@pytest.mark.asyncio
async def test_release_cancels_after_sitting_hot_and_clears_the_screen(monkeypatch):
    """The extract is done and the nozzle is still hot. Cancel, then clear."""
    client = Mock()
    clock = {"t": 0.0}
    calls = {"n": 0}

    async def _get():
        calls["n"] += 1
        if client.job_control.cancel_print_job.await_count:
            state, current = "completed", 200.0
        elif calls["n"] == 1:
            state, current = "printing", 40.0
        else:
            state, current = "printing", 200.0
        info = Mock()
        info.machine_state = Mock(value=state)
        info.tool_temps = [Mock(current=25.0), Mock(current=25.0), Mock(current=current)]
        return info

    client.info.get = _get
    client.job_control.cancel_print_job = AsyncMock(return_value=True)
    client.job_control.clear_platform = AsyncMock(return_value=True)
    hass, entry, _coordinator, added = _setup(client)
    await button_setup(hass, entry, added.extend)
    button = next(entity for entity in added if entity.entity_description.tool_number == 3)

    async def _sleep(seconds):
        clock["t"] += seconds

    monkeypatch.setattr("custom_components.flashforge_test.button.asyncio.sleep", _sleep)
    monkeypatch.setattr("custom_components.flashforge_test.button.time.monotonic", lambda: clock["t"])

    await button._finish_release(3)

    client.job_control.cancel_print_job.assert_awaited_once()
    client.job_control.clear_platform.assert_awaited_once()
