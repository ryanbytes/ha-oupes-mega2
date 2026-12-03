"""OUPES Mega 2 DataUpdateCoordinator — direct TCP polling, no MQTT."""
from __future__ import annotations

import json
import math
import socket
import time
import logging
from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

_LOGGER = logging.getLogger(__name__)

POLL_INTERVAL = timedelta(seconds=3)
THRESHOLD = 3        # watts — below this is noise
REQUIRED_ATTRS = frozenset({1, 5, 21, 22, 23})
ENERGY_COUNTERS = {
    "energy_solar_kwh": "_energy_solar_kwh",
    "energy_ac_in_kwh": "_energy_ac_in_kwh",
    "energy_ac_out_kwh": "_energy_ac_out_kwh",
}

ATTR_GROUPS = [
    [1, 3, 4, 30, 32, 51, 105],
    [5, 21, 22, 23],
]


class DeviceAuthenticationError(ConnectionError):
    """The device explicitly rejected the subscription."""


def _parse_lines(raw: bytes, *, subscription: bool = False) -> dict[int, float | int]:
    """Decode complete JSON lines, ignoring unrelated or malformed data."""
    data: dict[int, float | int] = {}
    for line in raw.splitlines():
        try:
            message = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(message, dict):
            continue
        result = message.get("res")
        if result not in (None, 0):
            if subscription:
                raise DeviceAuthenticationError("OUPES rejected the subscription")
            continue
        msg = message.get("msg")
        attrs = msg.get("data") if isinstance(msg, dict) else None
        if not isinstance(attrs, dict):
            continue
        for key, value in attrs.items():
            if type(value) not in (int, float):
                continue
            if isinstance(value, float) and not math.isfinite(value):
                continue
            try:
                data[int(key)] = value
            except ValueError:
                continue
    return data


def _missing_attrs(data: dict[int, float | int]) -> set[int]:
    missing = REQUIRED_ATTRS.difference(data)
    status = data.get(1)
    if status is not None and (status < 0 or status != int(status)):
        return missing | {1}
    return missing


class _DeviceConnection:
    """Persistent TCP connection to the OUPES device."""

    def __init__(self, host: str, port: int, device_id: str, device_key: str) -> None:
        self._host = host
        self._port = port
        self._device_id = device_id
        self._device_key = device_key
        self._sock: socket.socket | None = None
        self._buffer = b""

    def close(self) -> None:
        self._buffer = b""
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _connect(self) -> None:
        """Open TCP socket and subscribe."""
        self.close()
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.settimeout(8)
            s.connect((self._host, self._port))
            subscribe = (
                f"cmd=subscribe&topic=device_{self._device_id}"
                f"&from=control&device_id={self._device_id}"
                f"&device_key={self._device_key}\r\n"
            )
            s.sendall(subscribe.encode())
            deadline = time.monotonic() + 3.0
            ack = b""
            while b"\n" not in ack and (remaining := deadline - time.monotonic()) > 0:
                s.settimeout(remaining)
                try:
                    chunk = s.recv(8192)
                except TimeoutError:
                    # Some firmware does not send an acknowledgement.
                    break
                if not chunk:
                    raise ConnectionError("Connection closed during subscription")
                ack += chunk
                if len(ack) > 65536:
                    raise ValueError("OUPES subscription acknowledgement is too large")
            i = ack.rfind(b"\n") + 1
            _parse_lines(ack[:i], subscription=True)
            self._buffer = ack[i:]
        except (OSError, ValueError):
            s.close()
            raise
        self._sock = s

    def query(self) -> dict[int, float | int]:
        """Send attr queries and return merged data. Reconnects if needed."""
        # Ensure we have a connection
        if self._sock is None:
            _LOGGER.debug("OUPES: no socket, connecting")
            self._connect()
            _LOGGER.debug("OUPES: connected OK")

        try:
            data = self._query_on_socket()
            _LOGGER.debug("OUPES: query OK, %d attrs", len(data))
            return data
        except DeviceAuthenticationError:
            self.close()
            raise
        except (OSError, ValueError) as err:
            # Connection went stale — reconnect once and retry
            _LOGGER.warning("OUPES socket stale (%s), reconnecting", err)
            try:
                self._connect()
                data = self._query_on_socket()
                _LOGGER.debug("OUPES: reconnect+query OK, %d attrs", len(data))
                return data
            except (OSError, ValueError):
                self.close()
                raise

    def _query_on_socket(self) -> dict[int, float | int]:
        """Send queries on the existing socket and read responses."""
        s = self._sock
        if s is None:
            raise ConnectionError("No socket")

        for attrs in ATTR_GROUPS:
            sn = str(int(time.time() * 1000))
            msg = json.dumps({"msg": {"attr": attrs}, "pv": 0, "cmd": 2, "sn": sn}) + "\r\n"
            s.sendall(msg.encode())
            time.sleep(0.05)

        data: dict[int, float | int] = {}
        deadline = time.monotonic() + 3.0
        while (remaining := deadline - time.monotonic()) > 0:
            s.settimeout(min(0.2 if not _missing_attrs(data) else 1.0, remaining))
            try:
                chunk = s.recv(8192)
            except TimeoutError:
                if not _missing_attrs(data) and not self._buffer:
                    break
                continue
            if not chunk:
                raise ConnectionError("Connection closed by device")
            self._buffer += chunk
            if len(self._buffer) > 65536:
                raise ValueError("OUPES response exceeds the buffer limit")
            end = self._buffer.rfind(b"\n") + 1
            if end:
                data.update(_parse_lines(self._buffer[:end]))
                self._buffer = self._buffer[end:]

        if missing := _missing_attrs(data):
            raise ValueError(f"OUPES response missing required attributes: {sorted(missing)}")
        return data


def _derive(raw: dict) -> dict:
    """Build the final sensor dict from raw attr data."""
    solar_w = round(raw[23], 1)
    total_in_w = round(raw[21], 1)
    ac_in_w = round(raw[22], 1)
    ac_out_w = round(raw[5], 1)
    battery_pct = raw.get(3)
    # The Cleanergy app maps attr 32 to tempFV, stored as tenths of a degree F.
    temp_f_raw = raw.get(32)
    temp_c = None if temp_f_raw is None else round(((temp_f_raw * 0.1) - 32) / 1.8, 1)
    time_remaining = raw.get(30)
    switch_value = int(raw[1])
    ac_output_on = bool(switch_value & 0b0001)
    dc_output_on = bool(switch_value & 0b0110)

    # Charge mode from actual power values (device attr 1 is unreliable)
    if solar_w > THRESHOLD and ac_in_w > THRESHOLD:
        charge_mode = "AC + Solar Charging"
    elif solar_w > THRESHOLD:
        charge_mode = "Solar Charging"
    elif ac_in_w > THRESHOLD:
        charge_mode = "AC Charging"
    elif battery_pct is not None and battery_pct >= 100:
        charge_mode = "Standby"
    else:
        charge_mode = "Discharging"

    ac_charging = ac_in_w > THRESHOLD

    return {
        "solar_power_w": solar_w,
        "ac_input_power_w": ac_in_w,
        "total_input_power_w": total_in_w,
        "ac_output_power_w": ac_out_w,
        "battery_pct": battery_pct,
        "temperature_c": temp_c,
        "time_remaining_min": time_remaining,
        "charge_mode": charge_mode,
        "ac_charging": ac_charging,
        "ac_output_on": ac_output_on,
        "dc_output_on": dc_output_on,
    }


class OupesMega2Coordinator(DataUpdateCoordinator):
    """Coordinator that polls the OUPES Mega 2 via TCP."""

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int,
        device_id: str,
        device_key: str,
    ) -> None:
        self.host = host
        self.port = port
        self.device_id = device_id
        self.device_key = device_key

        self._conn = _DeviceConnection(host, port, device_id, device_key)

        # Cumulative energy accumulators (kWh), restored by energy sensor on startup
        self._energy_solar_kwh: float = 0.0
        self._energy_ac_in_kwh: float = 0.0
        self._energy_ac_out_kwh: float = 0.0
        self._last_update_time: float | None = None

        super().__init__(hass, _LOGGER, name="OUPES Mega 2", update_interval=POLL_INTERVAL)

    def close(self) -> None:
        """Release the persistent device connection."""
        self._conn.close()

    def restore_energy(self, key: str, value: float) -> None:
        """Restore one counter independently of the first polling snapshot."""
        if math.isfinite(value) and value >= 0:
            setattr(self, ENERGY_COUNTERS[key], value)

    def energy_value(self, key: str) -> float:
        return round(getattr(self, ENERGY_COUNTERS[key]), 4)

    def _accumulate_energy(self, data: dict) -> None:
        """Integrate W readings into kWh accumulators using elapsed time."""
        now = time.monotonic()
        if self._last_update_time is not None:
            elapsed_h = (now - self._last_update_time) / 3600.0
            # Do not estimate energy across a long pause with no measurements.
            if elapsed_h <= POLL_INTERVAL.total_seconds() * 2 / 3600.0:
                self._energy_solar_kwh += max(data["solar_power_w"], 0) * elapsed_h / 1000.0
                self._energy_ac_in_kwh += max(data["ac_input_power_w"], 0) * elapsed_h / 1000.0
                self._energy_ac_out_kwh += max(data["ac_output_power_w"], 0) * elapsed_h / 1000.0
        self._last_update_time = now

    def _do_query(self) -> dict[int, float | int]:
        """Blocking query using persistent connection."""
        return self._conn.query()

    async def _async_update_data(self) -> dict:
        try:
            raw = await self.hass.async_add_executor_job(self._do_query)
            if missing := _missing_attrs(raw):
                raise ValueError(f"OUPES response missing required attributes: {sorted(missing)}")
            data = _derive(raw)
        except (OSError, ValueError) as err:
            self._last_update_time = None
            raise UpdateFailed(f"Cannot get a complete OUPES reading: {err}") from err
        self._accumulate_energy(data)
        return data
