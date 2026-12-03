"""Exercise config flow, update availability and restore in real HA Core."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil

from homeassistant import bootstrap, loader
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event

DOMAIN = "oupes_mega2"
DEVICE = "test-mega2"


class Station:
    mode = "good"
    connections = 0

    async def handle(self, reader, writer):
        self.connections += 1
        try:
            await reader.readline()
            if self.mode == "reject":
                writer.write(b'{"res":')
                await writer.drain()
                await asyncio.sleep(0.01)
                writer.write(b'1}\r\n')
                await writer.drain()
                return
            writer.write(b'{"res":0}\r\n')
            await writer.drain()
            while line := await reader.readline():
                wanted = json.loads(line)["msg"]["attr"]
                readings = {1: 1, 3: 80, 5: 100, 21: 200, 22: 0, 23: 200}
                if self.mode == "partial":
                    readings = {3: 80}
                if self.mode == "zero":
                    readings.update({1: 0, 5: 0, 21: 0, 23: 0})
                response = {"res": 0, "msg": {"data": {n: readings[n] for n in wanted if n in readings}}}
                encoded = (json.dumps(response) + "\r\n").encode()
                midpoint = len(encoded) // 2
                writer.write(encoded[:midpoint])
                await writer.drain()
                await asyncio.sleep(0.01)
                writer.write(encoded[midpoint:])
                await writer.drain()
        finally:
            self.connections -= 1
            writer.close()
            await writer.wait_closed()


def snapshot_callback(transitions):
    @callback
    def capture(event):
        state = event.data["new_state"]
        if state and state.state not in {"unavailable", "unknown"}:
            transitions.append(float(state.state))
    return capture


async def start_hass(config_dir, watched_entity=None, transitions=None):
    hass = HomeAssistant(str(config_dir))
    loader.async_setup(hass)
    if watched_entity:
        async_track_state_change_event(
            hass, [watched_entity], snapshot_callback(transitions)
        )
    config = {"homeassistant": {"name": "OUPES tests", "latitude": 0, "longitude": 0, "elevation": 0, "unit_system": "metric", "time_zone": "UTC"}}
    assert await bootstrap.async_from_config_dict(config, hass) is hass
    await hass.async_start()
    return hass


def entity_id(hass, platform, key):
    uid = f"oupes_mega2_{DEVICE}_{key}"
    result = er.async_get(hass).async_get_entity_id(platform, DOMAIN, uid)
    assert result
    return result


async def exercise(config_dir):
    target = config_dir / "custom_components" / DOMAIN
    shutil.copytree(Path(__file__).parents[1] / "custom_components" / DOMAIN, target)
    station = Station()
    async with await asyncio.start_server(station.handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        cfg = {"host": "127.0.0.1", "port": port, "device_id": DEVICE, "device_key": "test-key"}
        hass = await start_hass(config_dir)
        station.mode = "reject"
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], cfg)
        assert result["errors"] == {"base": "invalid_auth"}
        station.mode = "good"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], cfg)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        entry = result["result"]
        await hass.async_block_till_done()
        solar = entity_id(hass, "sensor", "solar_power_w")
        total = entity_id(hass, "sensor", "energy_solar_kwh")
        ac_out = entity_id(hass, "binary_sensor", "ac_output_on")
        assert float(hass.states.get(solar).state) == 200
        assert hass.states.get(ac_out).state == "on"
        c = hass.data[DOMAIN][entry.entry_id]

        # Manually refresh the real coordinator while the simulated wire data changes.
        station.mode = "partial"
        await c.async_refresh()
        assert hass.states.get(solar).state == "unavailable"
        assert hass.states.get(ac_out).state == "unavailable"
        station.mode = "zero"
        await c.async_refresh()
        assert float(hass.states.get(solar).state) == 0
        assert hass.states.get(ac_out).state == "off"
        station.mode = "good"
        c.restore_energy("energy_solar_kwh", 12.345)
        await c.async_refresh()
        saved = float(hass.states.get(total).state)
        assert saved >= 12.345
        await hass.async_stop(force=True)
        c.close()  # The actual process would close its file descriptors at exit.

        # Reuse HA's own persisted entity registry and restore-state data.
        del hass
        transitions = []
        hass = await start_hass(config_dir, total, transitions)
        await hass.async_block_till_done()
        assert entity_id(hass, "sensor", "solar_power_w") == solar
        assert entity_id(hass, "sensor", "energy_solar_kwh") == total
        assert float(hass.states.get(total).state) >= saved
        assert transitions and transitions[0] >= saved
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert hass.data[DOMAIN].get(entry.entry_id) is None
        async with asyncio.timeout(2):
            while station.connections:
                await asyncio.sleep(0.02)
        await hass.async_stop(force=True)


def test_full_home_assistant_lifecycle(tmp_path):
    asyncio.run(exercise(tmp_path))
