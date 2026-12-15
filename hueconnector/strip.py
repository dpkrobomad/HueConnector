"""Bluetooth LE driver for ELK-BLEDOM / ELK-BLEDDM LED strip controllers.

These cheap controllers (apps: "duoCo Strip", "Lotus Lantern") take 9-byte
commands written to characteristic FFF3 and report nothing back, so the state
here is simply the last one sent. Nothing is written until the first command,
so restarting the bridge never changes the strip. Brightness and colour are separate commands:
colour is sent at full value and brightness scales it.

Music mode uses the controller's own microphone. Its commands use 0x07 as the
second byte (LotusLamp X format); the 0x04 variants published for other
controllers are ignored by this strip.
"""
from __future__ import annotations

import asyncio
import colorsys
import logging
from dataclasses import dataclass, replace
from typing import Callable, List, Optional

from bleak import BleakClient, BleakScanner

log = logging.getLogger(__name__)

CHAR_WRITE = "0000fff3-0000-1000-8000-00805f9b34fb"


def _cmd(*body: int) -> bytes:
    return bytes([0x7E, 0x00, *body, 0xEF])


def power_cmd(on: bool) -> bytes:
    return _cmd(0x04, 0xF0 if on else 0x00, 0x00, 0x01 if on else 0x00, 0xFF, 0x00)


def brightness_cmd(pct: int) -> bytes:
    return _cmd(0x01, max(0, min(100, pct)), 0x00, 0x00, 0x00, 0x00)


def mic_cmd(on: bool) -> bytes:
    return bytes([0x7E, 0x07, 0x07, 0x01 if on else 0x00, 0xFF, 0xFF, 0xFF, 0x00, 0xEF])


def sensitivity_cmd(pct: int) -> bytes:
    level = round(max(0, min(100, pct)) * 255 / 100)
    return bytes([0x7E, 0x07, 0x06, level, 0xFF, 0xFF, 0xFF, 0x00, 0xEF])


def colour_cmd(hue: float, sat: float) -> bytes:
    r, g, b = colorsys.hsv_to_rgb((hue % 360) / 360.0, max(0.0, min(100.0, sat)) / 100.0, 1.0)
    return _cmd(0x05, 0x03, round(r * 255), round(g * 255), round(b * 255), 0x00)


@dataclass(frozen=True)
class StripState:
    on: bool = False
    brightness: int = 100  # 1..100 %
    hue: float = 0.0  # 0..360
    saturation: float = 0.0  # 0..100; 0 = white
    music: bool = False  # react to sound through the controller's microphone
    sensitivity: int = 50  # microphone sensitivity, 1..100 %


Listener = Callable[[StripState], None]


class LedStrip:
    def __init__(self, address: str, name: str, *, connect_timeout: float = 20.0, max_backoff: float = 60.0) -> None:
        self.address = address
        self.name = name
        self.connect_timeout = connect_timeout
        self.max_backoff = max_backoff
        self.state = StripState()
        self._sent: Optional[StripState] = None  # what the strip has; None = unknown, send everything
        self._dirty = False  # a command is waiting to be written
        self._listeners: List[Listener] = []
        self._client: Optional[BleakClient] = None
        self._tasks: List[asyncio.Task] = []
        self._wake: Optional[asyncio.Event] = None
        self._connected: Optional[asyncio.Event] = None

    @property
    def connected(self) -> bool:
        return bool(self._connected and self._connected.is_set())

    def add_listener(self, listener: Listener) -> None:
        self._listeners.append(listener)

    def set(
        self,
        *,
        on: Optional[bool] = None,
        brightness: Optional[int] = None,
        hue: Optional[float] = None,
        saturation: Optional[float] = None,
        music: Optional[bool] = None,
        sensitivity: Optional[int] = None,
    ) -> None:
        """Change the target state. Non-blocking; the writer sends only what differs.

        Music mode needs the strip on; turning the strip off or choosing a
        colour leaves music mode.
        """
        changes = {
            k: v
            for k, v in (
                ("on", on), ("brightness", brightness), ("hue", hue), ("saturation", saturation),
                ("music", music), ("sensitivity", sensitivity),
            )
            if v is not None
        }
        for key in ("brightness", "sensitivity"):
            if key in changes:
                changes[key] = int(max(1, min(100, round(changes[key]))))
        if changes.get("music"):
            changes.setdefault("on", True)
        if changes.get("on") is False or (("hue" in changes or "saturation" in changes) and "music" not in changes):
            changes["music"] = False
        new = replace(self.state, **changes)
        if new == self.state:
            return
        self.state = new
        self._dirty = True
        log.info("%s state: %s", self.name, new)
        for listener in self._listeners:
            try:
                listener(new)
            except Exception:
                log.exception("Strip listener failed")
        if self._wake is not None:
            self._wake.set()

    async def start(self) -> None:
        self._wake = asyncio.Event()
        self._connected = asyncio.Event()
        self._tasks = [asyncio.ensure_future(self._connection_loop()), asyncio.ensure_future(self._writer_loop())]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        client, self._client = self._client, None
        if client is not None:
            try:
                await client.disconnect()
            except Exception as exc:
                log.debug("Disconnect error ignored: %s", exc)

    # ---------------------------------------------------------------- internal

    async def _connection_loop(self) -> None:
        assert self._connected is not None and self._wake is not None
        backoff = 1.0
        while True:
            try:
                log.info("Connecting to strip %s", self.address)
                device = await BleakScanner.find_device_by_address(self.address, timeout=self.connect_timeout)
                if device is None:
                    raise ConnectionError(f"strip {self.address} was not found")
                gone = asyncio.Event()
                client = BleakClient(device, disconnected_callback=lambda _c: gone.set(), timeout=self.connect_timeout)
                await client.connect()
                self._client = client
                self._sent = None  # the strip may have been changed by its remote or app
                log.info("Connected to strip %s", self.address)
                self._connected.set()
                self._wake.set()
                backoff = 1.0
                await gone.wait()
                log.warning("Strip disconnected")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Strip connection problem: %s", exc)
            self._connected.clear()
            client, self._client = self._client, None
            if client is not None:
                try:
                    await client.disconnect()
                except Exception:
                    pass
            log.info("Reconnecting to strip in %.0fs", backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, self.max_backoff)

    async def _writer_loop(self) -> None:
        assert self._wake is not None and self._connected is not None
        while True:
            await self._wake.wait()
            self._wake.clear()
            if not self._dirty:
                continue
            await self._connected.wait()
            await asyncio.sleep(0.05)  # let a burst of slider updates settle
            target, sent = self.state, self._sent
            try:
                for packet in self._packets(target, sent):
                    assert self._client is not None
                    await self._client.write_gatt_char(CHAR_WRITE, packet, response=False)
                self._sent = target
                if self.state == target:
                    self._dirty = False
                else:
                    self._wake.set()  # changed while writing
            except Exception as exc:
                log.warning("Strip write failed: %s", exc)
                self._sent = None

    @staticmethod
    def _packets(target: StripState, sent: Optional[StripState]) -> List[bytes]:
        if not target.on:
            return [] if sent is not None and not sent.on else [power_cmd(False)]
        out = []
        if sent is None or not sent.on:
            out.append(power_cmd(True))
        if target.music:
            # Same order as the app: mic on, then sensitivity. A brightness or
            # colour command here would drop the strip out of music mode.
            if sent is None or not sent.music:
                out.append(mic_cmd(True))
            if sent is None or not sent.music or sent.sensitivity != target.sensitivity:
                out.append(sensitivity_cmd(target.sensitivity))
            return out
        leaving_music = sent is None or sent.music
        if leaving_music and sent is not None:
            out.append(mic_cmd(False))
        if leaving_music or (sent.hue, sent.saturation) != (target.hue, target.saturation):
            out.append(colour_cmd(target.hue, target.saturation))
        if leaving_music or sent.brightness != target.brightness:
            out.append(brightness_cmd(target.brightness))
        return out
