"""HomeKit Lightbulb accessory (HAP-python) backed by a HueBulb."""
from __future__ import annotations

import colorsys
import logging
from typing import Any, Dict, Optional, Sequence, Tuple

from pyhap.accessory import Accessory
from pyhap.const import CATEGORY_LIGHTBULB

from .bulb import MAX_LEVEL, MAX_MIREDS, MIN_MIREDS, HueBulb, LightState
from .colour import rgb_to_xy
from .strip import LedStrip, StripState

log = logging.getLogger(__name__)


def pct_to_level(pct: float) -> int:
    return max(1, min(MAX_LEVEL, round(pct * MAX_LEVEL / 100)))


def level_to_pct(level: int) -> int:
    return max(1, min(100, round(level * 100 / MAX_LEVEL)))


def hs_to_xy(hue: float, sat: float) -> Tuple[float, float]:
    """HomeKit hue (0-360) / saturation (0-100) -> CIE xy (Philips wide-gamut formula)."""
    return rgb_to_xy(*colorsys.hsv_to_rgb(hue / 360.0, sat / 100.0, 1.0))


class HueLight(Accessory):
    category = CATEGORY_LIGHTBULB

    def __init__(self, driver, display_name: str, bulb: HueBulb, strips: Sequence[LedStrip] = ()) -> None:
        super().__init__(driver, display_name)
        self.bulb = bulb

        chars = ["On", "Brightness"]
        if bulb.color_temperature:
            chars.append("ColorTemperature")
        if bulb.color:
            chars += ["Hue", "Saturation"]
        serv = self.add_preload_service("Lightbulb", chars=chars)

        self.char_on = serv.configure_char("On", value=False)
        self.char_brightness = serv.configure_char("Brightness", value=100)
        self.char_ct = (
            serv.configure_char(
                "ColorTemperature",
                properties={"minValue": MIN_MIREDS, "maxValue": MAX_MIREDS},
                value=366,
            )
            if bulb.color_temperature
            else None
        )
        self.char_hue = serv.configure_char("Hue", value=0) if bulb.color else None
        self.char_sat = serv.configure_char("Saturation", value=0) if bulb.color else None

        # One callback per HomeKit request, with every characteristic it touched,
        # so "on + 40%" arrives as a single change.
        serv.setter_callback = self._on_homekit_set

        self.set_info_service(
            manufacturer="Signify (via HueConnector)",
            model="Hue Bluetooth bulb",
            serial_number=bulb.address.replace(":", ""),
        )
        bulb.add_listener(self._on_bulb_state)
        # Extra lights ride on this accessory as more Lightbulb services, so an
        # existing pairing picks them up without scanning a new code.
        self.strips = [StripService(self, strip) for strip in strips]
        self.music = [MusicService(self, strip) for strip in strips]

    # HomeKit -> bulb
    def _on_homekit_set(self, values: Dict[str, Any]) -> None:
        log.info("HomeKit set: %s", values)
        changes: Dict[str, Any] = {}
        if "On" in values:
            changes["on"] = bool(values["On"])
        if "Brightness" in values:
            pct = values["Brightness"]
            if pct <= 0:
                changes["on"] = False
            else:
                changes["brightness"] = pct_to_level(pct)
        if "ColorTemperature" in values:
            changes["mireds"] = int(values["ColorTemperature"])
        if self.char_hue is not None and ("Hue" in values or "Saturation" in values):
            hue = values.get("Hue", self.char_hue.value)
            sat = values.get("Saturation", self.char_sat.value)
            changes["xy"] = hs_to_xy(hue, sat)
        self.bulb.set(**changes)

    # bulb -> HomeKit (wall switch, Hue app, HTTP API, reconnect refresh)
    def _on_bulb_state(self, state: LightState) -> None:
        self._push(self.char_on, state.on)
        if state.brightness:
            self._push(self.char_brightness, level_to_pct(state.brightness))
        if self.char_ct is not None and state.mireds:
            self._push(self.char_ct, state.mireds)

    @staticmethod
    def _push(char, value: Optional[Any]) -> None:
        if value is not None and char.value != value:
            char.set_value(value)


class StripService:
    """A colour Lightbulb service on the bridge accessory, backed by an LED strip."""

    def __init__(self, accessory: Accessory, strip: LedStrip) -> None:
        self.strip = strip
        serv = accessory.add_preload_service("Lightbulb", chars=["On", "Brightness", "Hue", "Saturation", "Name"])
        serv.configure_char("Name", value=strip.name)
        st = strip.state
        self.char_on = serv.configure_char("On", value=st.on)
        self.char_brightness = serv.configure_char("Brightness", value=st.brightness)
        self.char_hue = serv.configure_char("Hue", value=st.hue)
        self.char_sat = serv.configure_char("Saturation", value=st.saturation)
        serv.setter_callback = self._on_homekit_set
        strip.add_listener(self._on_strip_state)

    def _on_homekit_set(self, values: Dict[str, Any]) -> None:
        log.info("HomeKit set %s: %s", self.strip.name, values)
        changes: Dict[str, Any] = {}
        if "On" in values:
            changes["on"] = bool(values["On"])
        if "Brightness" in values:
            if values["Brightness"] <= 0:
                changes["on"] = False
            else:
                changes["brightness"] = values["Brightness"]
        if "Hue" in values:
            changes["hue"] = values["Hue"]
        if "Saturation" in values:
            changes["saturation"] = values["Saturation"]
        self.strip.set(**changes)

    def _on_strip_state(self, state: StripState) -> None:
        HueLight._push(self.char_on, state.on)
        HueLight._push(self.char_brightness, state.brightness)
        HueLight._push(self.char_hue, state.hue)
        HueLight._push(self.char_sat, state.saturation)


class MusicService:
    """Music mode of an LED strip as a dimmable light: On = react to sound, Brightness = mic sensitivity."""

    def __init__(self, accessory: Accessory, strip: LedStrip) -> None:
        self.strip = strip
        serv = accessory.add_preload_service("Lightbulb", chars=["On", "Brightness", "Name"])
        serv.configure_char("Name", value=f"{strip.name} Music")
        self.char_on = serv.configure_char("On", value=strip.state.music)
        self.char_sensitivity = serv.configure_char("Brightness", value=strip.state.sensitivity)
        serv.setter_callback = self._on_homekit_set
        strip.add_listener(self._on_strip_state)

    def _on_homekit_set(self, values: Dict[str, Any]) -> None:
        log.info("HomeKit set %s Music: %s", self.strip.name, values)
        changes: Dict[str, Any] = {}
        if "On" in values:
            changes["music"] = bool(values["On"])
        if "Brightness" in values:
            if values["Brightness"] <= 0:
                changes["music"] = False
            else:
                changes["sensitivity"] = values["Brightness"]
                changes.setdefault("music", True)
        if changes.get("music") is False:
            changes["on"] = True  # back to the plain colour, not off
        self.strip.set(**changes)

    def _on_strip_state(self, state: StripState) -> None:
        HueLight._push(self.char_on, state.music)
        HueLight._push(self.char_sensitivity, state.sensitivity)
