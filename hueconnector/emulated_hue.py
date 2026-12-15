"""Emulated Philips Hue Bridge so an Amazon Echo can find and control the bulb.

Echo devices look for Hue bridges on the local network with SSDP, read
/description.xml from port 80, then use a handful of Hue REST endpoints:

  POST /api                          create a user (always succeeds)
  GET  /api/{user}                   full state
  GET  /api/{user}/lights            every light
  GET  /api/{user}/lights/{id}       one light
  PUT  /api/{user}/lights/{id}/state on / bri / ct

Every request lands on the same HueBulb as HomeKit and the HTTP API.

Alexa always talks to port 80. If something else already owns port 80, run
this on another port and have that server forward /description.xml, POST /api
and /api/<username>/ here (see the README).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import socket
import struct
import time
import colorsys
from typing import Any, Dict, Optional, Sequence

from aiohttp import web

from .bulb import MAX_LEVEL, MAX_MIREDS, MIN_LEVEL, MIN_MIREDS, HueBulb
from .colour import rgb_to_xy
from .strip import LedStrip

log = logging.getLogger(__name__)

SSDP_ADDR = "239.255.255.250"
SSDP_PORT = 1900
LIGHT_ID = "1"
USERNAME = "hueconnector"  # handed to every client; lets a proxy route /api/hueconnector/ here
COMMAND_HOLD_S = 10.0  # how long a command's values override the bulb's last reported state
_ST_MATCH = ("ssdp:all", "upnp:rootdevice", "urn:schemas-upnp-org:device:basic:1")


def local_ip() -> str:
    """The LAN address other devices reach this machine on."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))  # no packet is sent
        return s.getsockname()[0]


def _ids(seed: str) -> Dict[str, str]:
    digest = hashlib.sha1(seed.encode()).hexdigest()
    mac = digest[:12]
    return {
        "mac": ":".join(mac[i : i + 2] for i in range(0, 12, 2)),
        "bridgeid": (mac[:6] + "fffe" + mac[6:]).upper(),
        "serial": mac,
        "uuid": f"2f402f80-da50-11e1-9b23-{mac}",
        "light_uid": "00:17:88:01:" + ":".join(digest[12 + i : 14 + i] for i in range(0, 8, 2)) + "-0b",
    }


class EmulatedHue:
    def __init__(
        self,
        bulb: HueBulb,
        name: str,
        *,
        host: str = "0.0.0.0",
        port: int = 80,
        advertise_ip: Optional[str] = None,
        advertise_port: int = 80,
        strips: Sequence[LedStrip] = (),
    ) -> None:
        self.bulb = bulb
        # Light "1" is the Hue bulb; strips follow as "2", "3", ...
        self.strips = {str(i + 2): strip for i, strip in enumerate(strips)}
        # then each strip's music mode, a dimmable light whose level is the mic sensitivity
        self.music = {str(i + 2 + len(strips)): strip for i, strip in enumerate(strips)}
        # Alexa reads back exactly what it set; remember ct/xy it chose for each strip
        self._strip_mode: Dict[str, Dict[str, Any]] = {}
        self.name = name
        self.host = host
        self.port = port
        self.advertise_ip = advertise_ip
        self.advertise_port = advertise_port
        self.ids = _ids(f"{bulb.address}|{name}")
        self._commanded: Dict[str, Any] = {}
        self._commanded_at = float("-inf")
        self._runner: Optional[web.AppRunner] = None
        self._ssdp: Optional[asyncio.DatagramTransport] = None

    # ---------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        ip = self.advertise_ip or local_ip()
        self._ip = ip
        app = web.Application(middlewares=[self._log])
        app.router.add_get("/description.xml", self.description)
        app.router.add_post("/api", self.create_user)
        app.router.add_post("/api/", self.create_user)
        app.router.add_get("/api/{user}", self.full_state)
        app.router.add_get("/api/{user}/config", self.config)
        app.router.add_get("/api/{user}/lights", self.lights)
        app.router.add_get("/api/{user}/lights/{id}", self.light)
        app.router.add_put("/api/{user}/lights/{id}/state", self.set_state)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, self.host, self.port).start()

        loop = asyncio.get_running_loop()
        self._ssdp, _ = await loop.create_datagram_endpoint(
            lambda: _SsdpResponder(self), sock=_multicast_socket(ip)
        )
        log.info(
            "Emulated Hue bridge for Alexa: http://%s:%d (advertised as %s:%d)",
            self.host, self.port, ip, self.advertise_port,
        )

    async def stop(self) -> None:
        if self._ssdp is not None:
            self._ssdp.close()
            self._ssdp = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    # ------------------------------------------------------------------- views

    @web.middleware
    async def _log(self, request: web.Request, handler):
        log.debug("Alexa %s %s from %s", request.method, request.path, request.remote)
        return await handler(request)

    @property
    def location(self) -> str:
        return f"http://{self._ip}:{self.advertise_port}/description.xml"

    async def description(self, _request: web.Request) -> web.Response:
        xml = f"""<?xml version="1.0" encoding="UTF-8" ?>
<root xmlns="urn:schemas-upnp-org:device-1-0">
<specVersion><major>1</major><minor>0</minor></specVersion>
<URLBase>http://{self._ip}:{self.advertise_port}/</URLBase>
<device>
<deviceType>urn:schemas-upnp-org:device:Basic:1</deviceType>
<friendlyName>HueConnector ({self._ip})</friendlyName>
<manufacturer>Royal Philips Electronics</manufacturer>
<manufacturerURL>http://www.philips.com</manufacturerURL>
<modelDescription>Philips hue Personal Wireless Lighting</modelDescription>
<modelName>Philips hue bridge 2015</modelName>
<modelNumber>BSB002</modelNumber>
<modelURL>http://www.meethue.com</modelURL>
<serialNumber>{self.ids["serial"]}</serialNumber>
<UDN>uuid:{self.ids["uuid"]}</UDN>
<presentationURL>index.html</presentationURL>
</device>
</root>
"""
        return web.Response(text=xml, content_type="text/xml")

    async def create_user(self, _request: web.Request) -> web.Response:
        log.info("Alexa paired with the emulated Hue bridge")
        return web.json_response([{"success": {"username": USERNAME}}])

    def _reported(self) -> Dict[str, Any]:
        """Bulb state, with just-commanded values on top while the BLE write is in flight.

        Alexa reads the light back right after a PUT and reports a problem if it
        doesn't match what it asked for.
        """
        s = self.bulb.state
        values = {"on": bool(s.on), "brightness": s.brightness or MAX_LEVEL, "mireds": s.mireds or 366}
        if time.monotonic() - self._commanded_at < COMMAND_HOLD_S:
            values.update(self._commanded)
        return values

    def _light_json(self) -> Dict[str, Any]:
        v = self._reported()
        state: Dict[str, Any] = {
            "on": v["on"],
            "bri": v["brightness"],
            "alert": "none",
            "mode": "homeautomation",
            "reachable": True,  # Alexa drops "unreachable" lights; commands queue while BLE reconnects
        }
        light: Dict[str, Any] = {
            "state": state,
            "type": "Dimmable light",
            "name": self.name,
            "modelid": "LWB010",
            "manufacturername": "Philips",
            "productname": "Hue white lamp",
            "uniqueid": self.ids["light_uid"],
            "swversion": "1.46.13_r26312",
        }
        if self.bulb.color_temperature:
            state["ct"] = v["mireds"]
            state["colormode"] = "ct"
            light.update(type="Color temperature light", modelid="LTW012", productname="Hue ambiance lamp")
            light["capabilities"] = {"control": {"ct": {"min": MIN_MIREDS, "max": MAX_MIREDS}}}
        return light

    def _all_lights(self) -> Dict[str, Any]:
        out = {LIGHT_ID: self._light_json()}
        out.update({lid: self._strip_json(lid, strip) for lid, strip in self.strips.items()})
        out.update({lid: self._music_json(strip) for lid, strip in self.music.items()})
        return out

    @staticmethod
    def _music_json(strip: LedStrip) -> Dict[str, Any]:
        st = strip.state
        return {
            "state": {
                "on": st.music,
                "bri": max(MIN_LEVEL, min(MAX_LEVEL, round(st.sensitivity * MAX_LEVEL / 100))),
                "alert": "none",
                "mode": "homeautomation",
                "reachable": True,
            },
            "type": "Dimmable light",
            "name": f"{strip.name} Music",
            "modelid": "LWB010",
            "manufacturername": "Philips",
            "productname": "Hue white lamp",
            "uniqueid": _strip_uid(strip.address + "|music"),
            "swversion": "1.46.13_r26312",
        }

    def _set_music(self, lid: str, strip: LedStrip, body: Dict[str, Any]) -> web.Response:
        log.info("Alexa set %s Music: %s", strip.name, body)
        prefix = f"/lights/{lid}/state/"
        changes: Dict[str, Any] = {}
        result = []
        if "on" in body:
            changes["music"] = bool(body["on"])
            result.append({"success": {prefix + "on": changes["music"]}})
        if "bri" in body:
            bri = max(MIN_LEVEL, min(MAX_LEVEL, int(body["bri"])))
            changes["sensitivity"] = bri * 100 / MAX_LEVEL
            changes.setdefault("music", True)
            result.append({"success": {prefix + "bri": bri}})
        if changes.get("music") is False:
            changes["on"] = True  # back to the plain colour, not off
        if changes:
            strip.set(**changes)
        return web.json_response(result)

    def _strip_json(self, lid: str, strip: LedStrip) -> Dict[str, Any]:
        st = strip.state
        r, g, b = colorsys.hsv_to_rgb(st.hue / 360.0, st.saturation / 100.0, 1.0)
        x, y = rgb_to_xy(r, g, b)
        mode = self._strip_mode.get(lid, {})
        if mode.get("hs") != (st.hue, st.saturation):
            mode = {}  # colour changed elsewhere (HomeKit, music mode)
        if "xy" in mode:
            x, y = mode["xy"]
        out = {
            "state": {
                "on": st.on,
                "bri": max(MIN_LEVEL, min(MAX_LEVEL, round(st.brightness * MAX_LEVEL / 100))),
                "hue": round(st.hue / 360.0 * 65535) % 65536,
                "sat": round(st.saturation / 100.0 * 254),
                "xy": [round(x, 4), round(y, 4)],
                "ct": 366,
                "effect": "none",
                "colormode": "hs",
                "alert": "none",
                "mode": "homeautomation",
                "reachable": True,
            },
            "type": "Extended color light",
            "name": strip.name,
            "modelid": "LCT015",
            "manufacturername": "Philips",
            "productname": "Hue color lamp",
            "uniqueid": _strip_uid(strip.address),
            "swversion": "1.46.13_r26312",
        }
        if "ct" in mode:
            out["state"].update(ct=mode["ct"], colormode="ct")
        elif "xy" in mode:
            out["state"]["colormode"] = "xy"
        return out

    def _set_strip(self, lid: str, strip: LedStrip, body: Dict[str, Any]) -> web.Response:
        log.info("Alexa set %s: %s", strip.name, body)
        prefix = f"/lights/{lid}/state/"
        changes: Dict[str, Any] = {}
        result = []
        if "on" in body:
            changes["on"] = bool(body["on"])
            result.append({"success": {prefix + "on": changes["on"]}})
        if "bri" in body:
            bri = max(MIN_LEVEL, min(MAX_LEVEL, int(body["bri"])))
            changes["brightness"] = bri * 100 / MAX_LEVEL
            changes.setdefault("on", True)
            result.append({"success": {prefix + "bri": bri}})
        if "hue" in body:
            changes["hue"] = int(body["hue"]) % 65536 * 360 / 65535
            result.append({"success": {prefix + "hue": int(body["hue"])}})
        if "sat" in body:
            changes["saturation"] = max(0, min(254, int(body["sat"]))) * 100 / 254
            result.append({"success": {prefix + "sat": int(body["sat"])}})
        if "xy" in body and "hue" not in body:
            hue, sat = _xy_to_hs(*body["xy"])
            changes.update(hue=hue, saturation=sat)
            result.append({"success": {prefix + "xy": body["xy"]}})
        if "ct" in body and "hue" not in body and "xy" not in body:
            # warm-to-cool white: no white channel, so fade from orange-ish to plain white
            ct = max(MIN_MIREDS, min(MAX_MIREDS, int(body["ct"])))
            changes.update(hue=30, saturation=(ct - MIN_MIREDS) * 60 / (MAX_MIREDS - MIN_MIREDS))
            result.append({"success": {prefix + "ct": ct}})
        if changes:
            strip.set(**changes)
        st = strip.state
        if "ct" in body and "hue" not in body and "xy" not in body:
            self._strip_mode[lid] = {"ct": ct, "hs": (st.hue, st.saturation)}
        elif "xy" in body and "hue" not in body:
            self._strip_mode[lid] = {"xy": [float(v) for v in body["xy"]], "hs": (st.hue, st.saturation)}
        elif "hue" in body or "sat" in body:
            self._strip_mode.pop(lid, None)
        return web.json_response(result)

    def _config_json(self) -> Dict[str, Any]:
        return {
            "name": "HueConnector",
            "mac": self.ids["mac"],
            "bridgeid": self.ids["bridgeid"],
            "modelid": "BSB002",
            "swversion": "1941132080",
            "apiversion": "1.41.0",
            "ipaddress": self._ip,
            "dhcp": True,
            "linkbutton": True,
            "whitelist": {USERNAME: {"name": "Alexa"}},
        }

    async def full_state(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {"lights": self._all_lights(), "groups": {}, "config": self._config_json()}
        )

    async def config(self, _request: web.Request) -> web.Response:
        return web.json_response(self._config_json())

    async def lights(self, _request: web.Request) -> web.Response:
        return web.json_response(self._all_lights())

    async def light(self, request: web.Request) -> web.Response:
        lid = request.match_info["id"]
        if lid in self.strips:
            return web.json_response(self._strip_json(lid, self.strips[lid]))
        if lid in self.music:
            return web.json_response(self._music_json(self.music[lid]))
        if lid != LIGHT_ID:
            return _error(3, f"/lights/{lid}", "resource not available")
        return web.json_response(self._light_json())

    async def set_state(self, request: web.Request) -> web.Response:
        lid = request.match_info["id"]
        if lid != LIGHT_ID and lid not in self.strips and lid not in self.music:
            return _error(3, f"/lights/{lid}", "resource not available")
        try:
            body = json.loads(await request.text() or "{}")
        except ValueError:
            return _error(2, f"/lights/{lid}/state", "body contains invalid json")
        if lid in self.strips:
            return self._set_strip(lid, self.strips[lid], body)
        if lid in self.music:
            return self._set_music(lid, self.music[lid], body)
        log.info("Alexa set: %s", body)

        changes: Dict[str, Any] = {}
        result = []
        prefix = f"/lights/{lid}/state/"
        if "on" in body:
            changes["on"] = bool(body["on"])
            result.append({"success": {prefix + "on": changes["on"]}})
        if "bri" in body:
            bri = max(MIN_LEVEL, min(MAX_LEVEL, int(body["bri"])))
            changes["brightness"] = bri
            changes.setdefault("on", True)
            result.append({"success": {prefix + "bri": bri}})
        if "ct" in body and self.bulb.color_temperature:
            ct = max(MIN_MIREDS, min(MAX_MIREDS, int(body["ct"])))
            changes["mireds"] = ct
            result.append({"success": {prefix + "ct": ct}})
        if changes:
            fresh = time.monotonic() - self._commanded_at < COMMAND_HOLD_S
            self._commanded = {**self._commanded, **changes} if fresh else dict(changes)
            self._commanded_at = time.monotonic()
            self.bulb.set(**changes)
        return web.json_response(result)


def _xy_to_hs(x: float, y: float):
    """CIE xy -> (hue 0-360, saturation 0-100), via sRGB."""
    y = y or 1e-6
    X, Y = x / y, 1.0
    Z = (1 - x - y) / y
    r = X * 1.656492 - Y * 0.354851 - Z * 0.255038
    g = -X * 0.707196 + Y * 1.655397 + Z * 0.036152
    b = X * 0.051713 - Y * 0.121364 + Z * 1.011530
    r, g, b = (max(0.0, c) for c in (r, g, b))
    m = max(r, g, b) or 1.0
    h, s, _v = colorsys.rgb_to_hsv(r / m, g / m, b / m)
    return h * 360, s * 100


def _strip_uid(address: str) -> str:
    d = hashlib.sha1(address.encode()).hexdigest()
    return "00:17:88:01:" + ":".join(d[i : i + 2] for i in range(0, 8, 2)) + "-0b"


def _error(kind: int, address: str, description: str) -> web.Response:
    return web.json_response([{"error": {"type": kind, "address": address, "description": description}}])


def _multicast_socket(ip: str) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sock.bind(("", SSDP_PORT))
    mreq = struct.pack("4s4s", socket.inet_aton(SSDP_ADDR), socket.inet_aton(ip))
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    sock.setblocking(False)
    return sock


class _SsdpResponder(asyncio.DatagramProtocol):
    def __init__(self, hue: EmulatedHue) -> None:
        self.hue = hue
        self.transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        text = data.decode(errors="ignore")
        if not text.startswith("M-SEARCH"):
            return
        st = ""
        for line in text.split("\r\n"):
            if line.lower().startswith("st:"):
                st = line[3:].strip()
        if st not in _ST_MATCH:
            return
        ids = self.hue.ids
        for st_out, usn in (
            ("upnp:rootdevice", f"uuid:{ids['uuid']}::upnp:rootdevice"),
            (f"uuid:{ids['uuid']}", f"uuid:{ids['uuid']}"),
            ("urn:schemas-upnp-org:device:basic:1", f"uuid:{ids['uuid']}"),
        ):
            reply = (
                "HTTP/1.1 200 OK\r\n"
                "CACHE-CONTROL: max-age=100\r\n"
                "EXT:\r\n"
                f"LOCATION: {self.hue.location}\r\n"
                "SERVER: Linux/3.14.0 UPnP/1.0 IpBridge/1.41.0\r\n"
                f"hue-bridgeid: {ids['bridgeid']}\r\n"
                f"ST: {st_out}\r\n"
                f"USN: {usn}\r\n"
                "\r\n"
            )
            assert self.transport is not None
            self.transport.sendto(reply.encode(), addr)
        log.debug("SSDP reply to %s (ST %s)", addr, st)
