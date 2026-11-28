"""ONVIF Profile S + RTSP H.264 Broadcast Channel Multiplexer."""

from __future__ import annotations

import base64
import collections
import datetime
import hashlib
import io
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote as urllib_unquote

from PIL import Image, ImageDraw, ImageFont

from .config import AppConfig, ChannelConfig

UNAUTHENTICATED_ACTIONS = (
    "GetSystemDateAndTime",
    "GetCapabilities",
    "GetServices",
    "GetDeviceInformation",
    "GetScopes",
    "GetNetworkInterfaces",
)


def detect_local_ip() -> str:
    """Detects primary outbound LAN IPv4 address using a zero-packet UDP connect."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # RFC 5737 TEST-NET-2 documentation address (no packet is transmitted on UDP connect)
        sock.connect(("198.51.100.1", 80))
        return sock.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        sock.close()


def load_font(size: int = 22, bold: bool = True):
    candidates = (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/arial.ttf",
    )
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return ImageFont.load_default()


class FrameMultiplexer:
    """
    Maintains a zero-CPU pre-allocated standby frame (~12 kbps H.264 skipped macroblocks)
    while immediately switching to live base cameras or higher-priority motion bursts.
    """

    PRIORITY_ORDER = ("override", "burst", "webrtc", "rtsp_burst", "snapshot_burst", "base", "live")

    def __init__(
        self,
        idle_label: str,
        width: int = 1280,
        height: int = 720,
        source_timeout_sec: float = 3.5,
        standby_cache_path: Optional[str] = None,
    ) -> None:
        self.idle_label = idle_label
        self.standby_label = idle_label
        self.standby_cache_path = standby_cache_path
        self.has_standby = False
        self.width = width
        self.height = height
        self.source_timeout_sec = source_timeout_sec
        self._lock = threading.Lock()
        self._sources: Dict[str, Tuple[float, bytes]] = {}
        self._splash_hold: Optional[Dict[str, object]] = None
        self._splash_token = 0
        self._frame_counter = 0
        self._active_source = "standby"
        self._idle_rgb, self._idle_jpeg = self._build_static_idle_frame()
        self._standby_rgb: bytes = self._idle_rgb
        self._standby_jpeg: bytes = self._idle_jpeg
        self._last_jpeg: bytes = self._standby_jpeg

        if self.standby_cache_path and os.path.isfile(self.standby_cache_path):
            try:
                with open(self.standby_cache_path, "rb") as cf:
                    self.set_standby_jpeg(cf.read(), label="__raw__", persist=False)
            except Exception:
                pass

    def _build_static_idle_frame(self) -> Tuple[bytes, bytes]:
        img = Image.new("RGB", (self.width, self.height), (0, 0, 0))
        draw = ImageDraw.Draw(img)
        font = load_font(38, bold=True)
        try:
            bbox = draw.textbbox((0, 0), self.idle_label, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        except Exception:
            tw, th = len(self.idle_label) * 18, 38
        draw.text(((self.width - tw) // 2, (self.height - th) // 2), self.idle_label, fill=(241, 245, 249), font=font)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=82)
        return img.tobytes(), buf.getvalue()

    def build_breaking_title_card(self, label: str) -> bytes:
        """Renders a crisp 1280x720 'BREAKING MOTION' broadcast slate while a stream warms up."""
        img = Image.new("RGB", (self.width, self.height), (8, 12, 20))
        draw = ImageDraw.Draw(img)
        cx, cy = self.width // 2, self.height // 2
        draw.rounded_rectangle((160, cy - 110, self.width - 160, cy + 110), radius=14, fill=(15, 23, 42), outline=(239, 68, 68), width=3)
        f_tag = load_font(22, bold=True)
        f_main = load_font(38, bold=True)
        f_sub = load_font(20, bold=False)
        tag = "LIVE MOTION ALERT  •  CHANNEL TAKEOVER"
        now_s = datetime.datetime.now().strftime("%b %d  •  %I:%M:%S %p").replace(" 0", " ")
        draw.text((cx - 240, cy - 78), tag, fill=(248, 113, 113), font=f_tag)
        draw.text((200, cy - 22), label[:42], fill=(248, 250, 252), font=f_main)
        draw.text((200, cy + 48), f"Connecting live camera stream  •  {now_s}", fill=(148, 163, 184), font=f_sub)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=86)
        return out.getvalue()

    def set_standby_jpeg(self, jpeg_bytes: bytes, label: Optional[str] = None, persist: bool = True) -> bool:
        if not jpeg_bytes or len(jpeg_bytes) < 256:
            return False
        try:
            img = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
            if img.size != (self.width, self.height):
                img = img.resize((self.width, self.height), Image.Resampling.BILINEAR)
            raw_lbl = (label or "").strip()
            badge_text = "" if raw_lbl == "__raw__" else (raw_lbl or self.standby_label or self.idle_label).strip()
            if badge_text:
                draw = ImageDraw.Draw(img)
                font = load_font(22, bold=True)
                bbox = draw.textbbox((0, 0), badge_text, font=font)
                tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
                pad_x, pad_y = 14, 8
                x0, y0 = 18, 16
                draw.rectangle((x0, y0, x0 + tw + pad_x * 2, y0 + th + pad_y * 2), fill=(14, 18, 24))
                draw.text((x0 + pad_x, y0 + pad_y - 1), badge_text, fill=(235, 242, 250), font=font)

            out_buf = io.BytesIO()
            img.save(out_buf, format="JPEG", quality=86)
            rgb_bytes = img.tobytes()
            jpg_out = out_buf.getvalue()
            with self._lock:
                self._standby_rgb = rgb_bytes
                self._standby_jpeg = jpg_out
                self.standby_label = badge_text or self.idle_label
                self.has_standby = True
                if self._active_source == "standby":
                    self._last_jpeg = jpg_out
            if persist and self.standby_cache_path:
                try:
                    os.makedirs(os.path.dirname(self.standby_cache_path), exist_ok=True)
                    with open(self.standby_cache_path, "wb") as wf:
                        wf.write(jpg_out)
                except Exception:
                    pass
            return True
        except Exception:
            return False

    def stamp_motion_banner(self, jpeg_bytes: bytes, banner: str) -> bytes:
        if not banner or not jpeg_bytes:
            return jpeg_bytes
        try:
            img = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
            if img.size != (self.width, self.height):
                img = img.resize((self.width, self.height), Image.Resampling.BILINEAR)
            draw = ImageDraw.Draw(img)
            font = load_font(22, bold=True)
            now_str = datetime.datetime.now().strftime("%b %d  %I:%M:%S %p").replace(" 0", " ")
            full_txt = f"REC • {banner.strip()} • {now_str}"
            bbox = draw.textbbox((0, 0), full_txt, font=font)
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            x0, y0, pad_x, pad_y = 18, 16, 16, 9
            draw.rounded_rectangle(
                (x0, y0, x0 + tw + pad_x * 2 + 22, y0 + th + pad_y * 2),
                radius=8,
                fill=(15, 23, 42),
                outline=(239, 68, 68),
                width=2,
            )
            draw.ellipse((x0 + 12, y0 + pad_y + 4, x0 + 24, y0 + pad_y + 16), fill=(239, 68, 68))
            draw.text((x0 + 32, y0 + pad_y - 1), full_txt, fill=(248, 250, 252), font=font)
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=86)
            return out.getvalue()
        except Exception:
            return jpeg_bytes

    def push_jpeg(self, source: str, jpeg_bytes: bytes, banner: str = "") -> bool:
        if not jpeg_bytes or len(jpeg_bytes) < 256:
            return False
        source_key = (source or "live").lower().strip()
        payload = self.stamp_motion_banner(jpeg_bytes, banner) if banner else jpeg_bytes
        with self._lock:
            self._sources[source_key] = (time.monotonic(), payload)
        return True

    def set_splash_hold(self, source: str, jpeg_bytes: bytes, duration_sec: float = 25.0, label: str = "") -> bool:
        if not jpeg_bytes or len(jpeg_bytes) < 256:
            return False
        dur = max(1.0, min(120.0, float(duration_sec)))
        with self._lock:
            self._splash_token += 1
            self._splash_hold = {
                "until_mono": time.monotonic() + dur,
                "source": (source or "override").lower().strip(),
                "jpeg": jpeg_bytes,
                "label": (label or "MOTION SNAPSHOT").strip(),
                "last_sec": -1,
                "rendered": jpeg_bytes,
            }
        return True

    def start_stream_splash(
        self,
        stream_url: str,
        duration_sec: float = 25.0,
        label: str = "LIVE MOTION",
        source: str = "override",
    ) -> bool:
        clean_url = (stream_url or "").strip()
        if not clean_url:
            return False
        dur = max(3.0, min(90.0, float(duration_sec)))
        title_jpg = self.build_breaking_title_card(label)
        with self._lock:
            self._splash_token += 1
            my_tok = self._splash_token
            self._splash_hold = {
                "until_mono": time.monotonic() + min(3.0, dur),
                "source": source,
                "jpeg": title_jpg,
                "label": label,
                "last_sec": int(time.time()),
                "rendered": title_jpg,
            }

        def _worker() -> None:
            cmd = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                *(["-rtsp_transport", "tcp"] if clean_url.startswith("rtsp://") else []),
                "-t",
                f"{dur:.1f}",
                "-i",
                clean_url,
                "-vf",
                f"fps=8,scale={self.width}:{self.height}",
                "-q:v",
                "4",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-",
            ]
            proc = None
            last_jpg = None
            t_end = time.monotonic() + dur
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=65536)
                buf = bytearray()
                while proc.poll() is None and proc.stdout is not None and time.monotonic() < t_end:
                    with self._lock:
                        if self._splash_token != my_tok:
                            break
                    chunk = proc.stdout.read(16384)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    while True:
                        soi = buf.find(b"\xff\xd8")
                        if soi < 0:
                            buf.clear()
                            break
                        eoi = buf.find(b"\xff\xd9", soi + 2)
                        if eoi < 0:
                            if soi > 0:
                                del buf[:soi]
                            break
                        frame = bytes(buf[soi : eoi + 2])
                        del buf[: eoi + 2]
                        last_jpg = frame
                        self.push_jpeg(source, frame, banner=label)
            except Exception:
                pass
            finally:
                if proc and proc.poll() is None:
                    try:
                        proc.kill()
                        proc.wait(timeout=2)
                    except Exception:
                        pass
                rem = t_end - time.monotonic()
                if last_jpg and rem > 2.0:
                    with self._lock:
                        if self._splash_token == my_tok:
                            self._splash_hold = {
                                "until_mono": t_end,
                                "source": source,
                                "jpeg": last_jpg,
                                "label": f"{label} (HOLD)",
                                "last_sec": -1,
                                "rendered": last_jpg,
                            }

        threading.Thread(target=_worker, name="ONVIF-StreamSplash", daemon=True).start()
        return True

    def get_active_source_and_frame(self) -> Tuple[str, Optional[bytes]]:
        now = time.monotonic()
        with self._lock:
            # High-priority burst/override sources preempt base camera AND splash holds
            for src in self.PRIORITY_ORDER[:5]:
                if src in self._sources:
                    ts, data = self._sources[src]
                    if (now - ts) <= self.source_timeout_sec:
                        self._active_source = src
                        return src, data

            if self._splash_hold is not None:
                if now <= float(self._splash_hold["until_mono"]):
                    cur_sec = int(time.time())
                    if cur_sec != self._splash_hold.get("last_sec"):
                        self._splash_hold["last_sec"] = cur_sec
                        self._splash_hold["rendered"] = self.stamp_motion_banner(
                            self._splash_hold["jpeg"],  # type: ignore[arg-type]
                            str(self._splash_hold.get("label") or "MOTION"),
                        )
                    src_h = str(self._splash_hold.get("source") or "override")
                    self._active_source = src_h
                    return src_h, self._splash_hold["rendered"]  # type: ignore[return-value]
                self._splash_hold = None

            # Base / lower-priority live sources
            for src, (ts, data) in self._sources.items():
                if (now - ts) <= self.source_timeout_sec:
                    self._active_source = src
                    return src, data

            self._active_source = "standby"
            return "standby", None

    def render_frame_rgb(self) -> bytes:
        self._frame_counter += 1
        _, jpeg_data = self.get_active_source_and_frame()
        if jpeg_data is not None:
            try:
                img = Image.open(io.BytesIO(jpeg_data)).convert("RGB")
                if img.size != (self.width, self.height):
                    img = img.resize((self.width, self.height), Image.Resampling.BILINEAR)
                self._last_jpeg = jpeg_data
                return img.tobytes()
            except Exception:
                pass
        self._last_jpeg = self._standby_jpeg
        return self._standby_rgb

    def get_snapshot_jpeg(self) -> bytes:
        return self._last_jpeg or self._standby_jpeg or self._idle_jpeg


def extract_xml_tag(xml_text: str, tag_name: str) -> Optional[str]:
    match = re.search(rf"<(?:\w+:)?{tag_name}(?:\s[^>]*)?>([^<]+)</(?:\w+:)?{tag_name}>", xml_text)
    return match.group(1).strip() if match else None


def verify_ws_security(body: str, username: str, password: str) -> Optional[bool]:
    ws_user = extract_xml_tag(body, "Username")
    if not ws_user:
        return None
    if ws_user != username:
        return False
    ws_pass = extract_xml_tag(body, "Password") or ""
    ws_nonce = extract_xml_tag(body, "Nonce")
    ws_created = extract_xml_tag(body, "Created")
    if ws_pass == password:
        return True
    if ws_nonce and ws_created:
        try:
            nonce_bytes = base64.b64decode(ws_nonce)
            sha = hashlib.sha1()
            sha.update(nonce_bytes)
            sha.update(ws_created.encode("utf-8"))
            sha.update(password.encode("utf-8"))
            expected = base64.b64encode(sha.digest()).decode("ascii")
            return ws_pass == expected
        except Exception:
            return False
    return False


def verify_http_auth(auth_header: Optional[str], method: str, username: str, password: str) -> Optional[bool]:
    if not auth_header:
        return None
    if auth_header.startswith("Basic "):
        try:
            decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8", errors="ignore")
            if ":" not in decoded:
                return False
            u, p = decoded.split(":", 1)
            return u == username and p == password
        except Exception:
            return False
    if auth_header.startswith("Digest "):
        params: Dict[str, str] = {}
        for m in re.finditer(r'(\w+)=(?:"([^"]+)"|([^\s,]+))', auth_header):
            params[m.group(1)] = m.group(2) if m.group(2) is not None else m.group(3)
        if params.get("username") != username:
            return False
        uri = params.get("uri", "/")
        nonce = params.get("nonce", "")
        nc = params.get("nc", "")
        cnonce = params.get("cnonce", "")
        qop = params.get("qop", "")
        resp = params.get("response", "")
        ha1 = hashlib.md5(f"{username}:ONVIF:{password}".encode("utf-8")).hexdigest()
        ha2 = hashlib.md5(f"{method}:{uri}".encode("utf-8")).hexdigest()
        if qop:
            expected = hashlib.md5(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}".encode("utf-8")).hexdigest()
        else:
            expected = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode("utf-8")).hexdigest()
        return resp.lower() == expected.lower()
    return False


def soap_envelope(body: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
    xmlns:tds="http://www.onvif.org/ver10/device/wsdl"
    xmlns:trt="http://www.onvif.org/ver10/media/wsdl"
    xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl"
    xmlns:tev="http://www.onvif.org/ver10/events/wsdl"
    xmlns:timg="http://www.onvif.org/ver20/imaging/wsdl"
    xmlns:tt="http://www.onvif.org/ver10/schema">
  <s:Body>{body}
  </s:Body>
</s:Envelope>"""


def soap_fault(code: str = "Sender", reason: str = "Not authorized") -> str:
    return soap_envelope(
        f"""
    <s:Fault>
      <s:Code><s:Value>s:{code}</s:Value></s:Code>
      <s:Reason><s:Text xml:lang="en">{reason}</s:Text></s:Reason>
    </s:Fault>"""
    )


def build_onvif_soap_response(
    action: str,
    service_ip: str,
    onvif_port: int,
    rtsp_port: int,
    channel: ChannelConfig,
    width: int = 1280,
    height: int = 720,
    fps: int = 10,
) -> str:
    now = datetime.datetime.now(datetime.timezone.utc)
    base_onvif = f"http://{service_ip}:{onvif_port}/onvif"
    rtsp_url = f"rtsp://{service_ip}:{rtsp_port}/{channel.rtsp_path}"
    snap_url = f"http://{service_ip}:{onvif_port}/snapshot.jpg"

    if "GetSystemDateAndTime" in action:
        return soap_envelope(
            f"""
    <tds:GetSystemDateAndTimeResponse>
      <tds:SystemDateAndTime>
        <tt:DateTimeType>NTP</tt:DateTimeType>
        <tt:DaylightSavings>false</tt:DaylightSavings>
        <tt:UTCDateTime>
          <tt:Time><tt:Hour>{now.hour}</tt:Hour><tt:Minute>{now.minute}</tt:Minute><tt:Second>{now.second}</tt:Second></tt:Time>
          <tt:Date><tt:Year>{now.year}</tt:Year><tt:Month>{now.month}</tt:Month><tt:Day>{now.day}</tt:Day></tt:Date>
        </tt:UTCDateTime>
      </tds:SystemDateAndTime>
    </tds:GetSystemDateAndTimeResponse>"""
        )

    if "GetDeviceInformation" in action:
        return soap_envelope(
            f"""
    <tds:GetDeviceInformationResponse>
      <tds:Manufacturer>{channel.manufacturer}</tds:Manufacturer>
      <tds:Model>{channel.name}</tds:Model>
      <tds:FirmwareVersion>1.0.0</tds:FirmwareVersion>
      <tds:SerialNumber>{channel.serial_number}</tds:SerialNumber>
      <tds:HardwareId>{channel.serial_number}</tds:HardwareId>
    </tds:GetDeviceInformationResponse>"""
        )

    if "GetCapabilities" in action:
        return soap_envelope(
            f"""
    <tds:GetCapabilitiesResponse>
      <tds:Capabilities>
        <tt:Device><tt:XAddr>{base_onvif}/device_service</tt:XAddr></tt:Device>
        <tt:Media>
          <tt:XAddr>{base_onvif}/media_service</tt:XAddr>
          <tt:StreamingCapabilities>
            <tt:RTPMulticast>false</tt:RTPMulticast>
            <tt:RTP_TCP>true</tt:RTP_TCP>
            <tt:RTP_RTSP_TCP>true</tt:RTP_RTSP_TCP>
          </tt:StreamingCapabilities>
        </tt:Media>
      </tds:Capabilities>
    </tds:GetCapabilitiesResponse>"""
        )

    if "GetServices" in action:
        return soap_envelope(
            f"""
    <tds:GetServicesResponse>
      <tds:Service>
        <tds:Namespace>http://www.onvif.org/ver10/device/wsdl</tds:Namespace>
        <tds:XAddr>{base_onvif}/device_service</tds:XAddr>
        <tds:Version><tt:Major>2</tt:Major><tt:Minor>0</tt:Minor></tds:Version>
      </tds:Service>
      <tds:Service>
        <tds:Namespace>http://www.onvif.org/ver10/media/wsdl</tds:Namespace>
        <tds:XAddr>{base_onvif}/media_service</tds:XAddr>
        <tds:Version><tt:Major>2</tt:Major><tt:Minor>0</tt:Minor></tds:Version>
      </tds:Service>
    </tds:GetServicesResponse>"""
        )

    if "GetScopes" in action:
        enc_name = channel.name.replace(" ", "%20")
        return soap_envelope(
            f"""
    <tds:GetScopesResponse>
      <tds:Scopes><tt:ScopeDef>Fixed</tt:ScopeDef><tt:ScopeItem>onvif://www.onvif.org/type/video_encoder</tt:ScopeItem></tds:Scopes>
      <tds:Scopes><tt:ScopeDef>Fixed</tt:ScopeDef><tt:ScopeItem>onvif://www.onvif.org/type/network_video_transmitter</tt:ScopeItem></tds:Scopes>
      <tds:Scopes><tt:ScopeDef>Configurable</tt:ScopeDef><tt:ScopeItem>onvif://www.onvif.org/name/{enc_name}</tt:ScopeItem></tds:Scopes>
      <tds:Scopes><tt:ScopeDef>Fixed</tt:ScopeDef><tt:ScopeItem>onvif://www.onvif.org/hardware/{channel.serial_number}</tt:ScopeItem></tds:Scopes>
      <tds:Scopes><tt:ScopeDef>Fixed</tt:ScopeDef><tt:ScopeItem>onvif://www.onvif.org/Profile/Streaming</tt:ScopeItem></tds:Scopes>
    </tds:GetScopesResponse>"""
        )

    if "GetNetworkInterfaces" in action:
        return soap_envelope(
            f"""
    <tds:GetNetworkInterfacesResponse>
      <tds:NetworkInterfaces token="eth0">
        <tt:Enabled>true</tt:Enabled>
        <tt:Info><tt:Name>eth0</tt:Name><tt:HwAddress>{channel.mac_address}</tt:HwAddress></tt:Info>
        <tt:IPv4>
          <tt:Enabled>true</tt:Enabled>
          <tt:Config><tt:Manual><tt:Address>{service_ip}</tt:Address><tt:PrefixLength>24</tt:PrefixLength></tt:Manual><tt:DHCP>false</tt:DHCP></tt:Config>
        </tt:IPv4>
      </tds:NetworkInterfaces>
    </tds:GetNetworkInterfacesResponse>"""
        )

    if "GetProfiles" in action or "GetProfile" in action:
        audio_xml = ""
        if channel.audio_udp_port > 0:
            audio_xml = """
        <tt:AudioSourceConfiguration token="asrc_0">
          <tt:Name>Channel_Mic</tt:Name><tt:UseCount>1</tt:UseCount><tt:SourceToken>audio_src_0</tt:SourceToken>
        </tt:AudioSourceConfiguration>
        <tt:AudioEncoderConfiguration token="aenc_0">
          <tt:Name>AAC_16k</tt:Name><tt:UseCount>1</tt:UseCount><tt:Encoding>AAC</tt:Encoding><tt:Bitrate>64</tt:Bitrate><tt:SampleRate>16</tt:SampleRate>
        </tt:AudioEncoderConfiguration>"""
        return soap_envelope(
            f"""
    <trt:GetProfilesResponse>
      <trt:Profiles token="profile_0" fixed="true">
        <tt:Name>{channel.name}</tt:Name>
        <tt:VideoSourceConfiguration token="vsrc_0">
          <tt:Name>VideoSource_0</tt:Name><tt:UseCount>1</tt:UseCount><tt:SourceToken>video_src_0</tt:SourceToken>
          <tt:Bounds x="0" y="0" width="{width}" height="{height}"/>
        </tt:VideoSourceConfiguration>
        <tt:VideoEncoderConfiguration token="venc_0">
          <tt:Name>{channel.name}</tt:Name><tt:UseCount>1</tt:UseCount><tt:Encoding>H264</tt:Encoding>
          <tt:Resolution><tt:Width>{width}</tt:Width><tt:Height>{height}</tt:Height></tt:Resolution>
          <tt:RateControl><tt:FrameRateLimit>{fps}</tt:FrameRateLimit><tt:BitrateLimit>3000</tt:BitrateLimit></tt:RateControl>
        </tt:VideoEncoderConfiguration>{audio_xml}
      </trt:Profiles>
    </trt:GetProfilesResponse>"""
        )

    if "GetVideoSources" in action:
        return soap_envelope(
            f"""
    <trt:GetVideoSourcesResponse>
      <trt:VideoSources token="video_src_0">
        <tt:Framerate>{fps}</tt:Framerate>
        <tt:Resolution><tt:Width>{width}</tt:Width><tt:Height>{height}</tt:Height></tt:Resolution>
      </trt:VideoSources>
    </trt:GetVideoSourcesResponse>"""
        )

    if "GetVideoSourceConfigurations" in action or "GetVideoSourceConfiguration" in action:
        return soap_envelope(
            f"""
    <trt:GetVideoSourceConfigurationsResponse>
      <trt:Configurations token="vsrc_0">
        <tt:Name>VideoSource_0</tt:Name><tt:UseCount>1</tt:UseCount><tt:SourceToken>video_src_0</tt:SourceToken>
        <tt:Bounds x="0" y="0" width="{width}" height="{height}"/>
      </trt:Configurations>
    </trt:GetVideoSourceConfigurationsResponse>"""
        )

    if "GetVideoEncoderConfigurationOptions" in action:
        return soap_envelope(
            f"""
    <trt:GetVideoEncoderConfigurationOptionsResponse>
      <trt:Options>
        <tt:QualityRange><tt:Min>1</tt:Min><tt:Max>100</tt:Max></tt:QualityRange>
        <tt:H264>
          <tt:ResolutionsAvailable><tt:Width>{width}</tt:Width><tt:Height>{height}</tt:Height></tt:ResolutionsAvailable>
          <tt:GovLengthRange><tt:Min>1</tt:Min><tt:Max>60</tt:Max></tt:GovLengthRange>
          <tt:FrameRateRange><tt:Min>1</tt:Min><tt:Max>30</tt:Max></tt:FrameRateRange>
          <tt:EncodingIntervalRange><tt:Min>1</tt:Min><tt:Max>4</tt:Max></tt:EncodingIntervalRange>
          <tt:H264ProfilesSupported>Main</tt:H264ProfilesSupported>
        </tt:H264>
      </trt:Options>
    </trt:GetVideoEncoderConfigurationOptionsResponse>"""
        )

    if "GetVideoEncoderConfigurations" in action or "GetVideoEncoderConfiguration" in action:
        return soap_envelope(
            f"""
    <trt:GetVideoEncoderConfigurationsResponse>
      <trt:Configurations token="venc_0">
        <tt:Name>{channel.name}</tt:Name><tt:UseCount>1</tt:UseCount><tt:Encoding>H264</tt:Encoding>
        <tt:Resolution><tt:Width>{width}</tt:Width><tt:Height>{height}</tt:Height></tt:Resolution>
        <tt:RateControl><tt:FrameRateLimit>{fps}</tt:FrameRateLimit><tt:BitrateLimit>1500</tt:BitrateLimit></tt:RateControl>
      </trt:Configurations>
    </trt:GetVideoEncoderConfigurationsResponse>"""
        )

    if "GetAudioSources" in action:
        return soap_envelope("<trt:GetAudioSourcesResponse/>")
    if "GetAudioSourceConfigurations" in action or "GetAudioSourceConfiguration" in action:
        return soap_envelope("<trt:GetAudioSourceConfigurationsResponse/>")
    if "GetAudioEncoderConfigurations" in action or "GetAudioEncoderConfiguration" in action:
        return soap_envelope("<trt:GetAudioEncoderConfigurationsResponse/>")
    if "GetAudioOutputs" in action:
        return soap_envelope("<trt:GetAudioOutputsResponse/>")
    if "GetAudioOutputConfigurations" in action:
        return soap_envelope("<trt:GetAudioOutputConfigurationsResponse/>")
    if "GetAudioDecoderConfigurations" in action:
        return soap_envelope("<trt:GetAudioDecoderConfigurationsResponse/>")

    if "GetStreamUri" in action:
        return soap_envelope(
            f"""
    <trt:GetStreamUriResponse>
      <trt:MediaUri>
        <tt:Uri>{rtsp_url}</tt:Uri>
        <tt:InvalidAfterConnect>false</tt:InvalidAfterConnect>
        <tt:InvalidAfterReboot>false</tt:InvalidAfterReboot>
        <tt:Timeout>PT60S</tt:Timeout>
      </trt:MediaUri>
    </trt:GetStreamUriResponse>"""
        )

    if "GetSnapshotUri" in action:
        return soap_envelope(
            f"""
    <trt:GetSnapshotUriResponse>
      <trt:MediaUri>
        <tt:Uri>{snap_url}</tt:Uri>
        <tt:InvalidAfterConnect>false</tt:InvalidAfterConnect>
        <tt:InvalidAfterReboot>false</tt:InvalidAfterReboot>
        <tt:Timeout>PT60S</tt:Timeout>
      </trt:MediaUri>
    </trt:GetSnapshotUriResponse>"""
        )

    return soap_envelope("<tds:GetCapabilitiesResponse/>")


class ONVIFRequestHandler(BaseHTTPRequestHandler):
    multiplexer: FrameMultiplexer
    channel: ChannelConfig
    app_cfg: AppConfig
    host_ip: str
    digest_nonces: Dict[str, float]

    def log_message(self, fmt: str, *args) -> None:
        return

    def _effective_ip(self) -> str:
        host_hdr = self.headers.get("Host", "")
        if host_hdr:
            ip_part = host_hdr.split(":")[0].strip()
            if ip_part and ip_part != "0.0.0.0":
                return ip_part
        return self.host_ip

    def _send_digest_challenge(self) -> None:
        nonce = secrets.token_hex(16)
        self.digest_nonces[nonce] = time.monotonic() + 300.0
        self.send_response(401)
        self.send_header("WWW-Authenticate", f'Digest realm="ONVIF", nonce="{nonce}", qop="auth"')
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", "12")
        self.end_headers()
        self.wfile.write(b"Unauthorized")

    def do_GET(self) -> None:
        eff_ip = self._effective_ip()
        if self.path.startswith("/snapshot"):
            jpg = self.multiplexer.get_snapshot_jpeg()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(jpg)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(jpg)
            return
        if self.path.startswith("/api/status"):
            src, _ = self.multiplexer.get_active_source_and_frame()
            payload = json.dumps(
                {
                    "status": "ok",
                    "channel": self.channel.channel_id,
                    "name": self.channel.name,
                    "base_mode": self.channel.base_mode.type,
                    "standby_label": self.multiplexer.standby_label,
                    "has_standby_image": self.multiplexer.has_standby,
                    "active_source": src,
                    "onvif_url": f"http://{eff_ip}:{self.channel.onvif_port}/onvif/device_service",
                    "rtsp_url": f"rtsp://{eff_ip}:{self.app_cfg.rtsp_port}/{self.channel.rtsp_path}",
                    "snapshot_url": f"http://{eff_ip}:{self.channel.onvif_port}/snapshot.jpg",
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        msg = f"{self.channel.name} ONVIF Channel Active".encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(msg)))
        self.end_headers()
        self.wfile.write(msg)

    def do_POST(self) -> None:
        content_len = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(content_len) if content_len > 0 else b""

        if self.path.startswith("/api/standby"):
            hdr_lbl = self.headers.get("X-Standby-Label", "").strip()
            if not hdr_lbl:
                suffix = urllib_unquote(self.path.split("/api/standby", 1)[1].strip("/").split("?")[0])
                hdr_lbl = suffix or "__raw__"
            ok = self.multiplexer.set_standby_jpeg(body, label=hdr_lbl)
            resp_b = json.dumps({"standby_updated": ok, "label": self.multiplexer.standby_label}).encode("utf-8")
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_b)))
            self.end_headers()
            self.wfile.write(resp_b)
            return

        if self.path.startswith("/api/splash"):
            ctype = self.headers.get("Content-Type", "").lower()
            lbl = self.headers.get("X-Splash-Label", "MOTION ALERT").strip()
            src = self.headers.get("X-Splash-Source", "override").strip()
            try:
                dur = float(self.headers.get("X-Splash-Duration", "25") or "25")
            except Exception:
                dur = 25.0
            ok = False
            mode_used = "freeze"
            if "application/json" in ctype and body:
                try:
                    jd = json.loads(body.decode("utf-8", errors="ignore"))
                    lbl = str(jd.get("label") or lbl).strip()
                    src = str(jd.get("source") or src).strip()
                    dur = float(jd.get("duration_sec") or dur)
                    if jd.get("stream_url") or jd.get("rtsp_url"):
                        mode_used = "stream"
                        ok = self.multiplexer.start_stream_splash(
                            str(jd.get("stream_url") or jd.get("rtsp_url")),
                            duration_sec=dur,
                            label=lbl,
                            source=src,
                        )
                    elif jd.get("jpeg_b64"):
                        raw_j = base64.b64decode(str(jd["jpeg_b64"]))
                        ok = self.multiplexer.set_splash_hold(src, raw_j, duration_sec=dur, label=lbl)
                    else:
                        title_j = self.multiplexer.build_breaking_title_card(lbl)
                        ok = self.multiplexer.set_splash_hold(src, title_j, duration_sec=dur, label=lbl)
                except Exception:
                    ok = False
            else:
                ok = self.multiplexer.set_splash_hold(src, body, duration_sec=dur, label=lbl)

            resp_s = json.dumps({"ok": ok, "mode": mode_used, "label": lbl, "duration_sec": dur}).encode("utf-8")
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_s)))
            self.end_headers()
            self.wfile.write(resp_s)
            return

        if self.path.startswith("/api/frame"):
            parts = self.path.split("/api/frame", 1)[1].strip("/").split("?")[0]
            source = parts or self.channel.default_source
            banner = self.headers.get("X-Frame-Banner", "").strip()
            ok = self.multiplexer.push_jpeg(source, body, banner=banner)
            resp_f = json.dumps({"pushed": ok, "source": source}).encode("utf-8")
            self.send_response(200 if ok else 400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_f)))
            self.end_headers()
            self.wfile.write(resp_f)
            return

        req_text = body.decode("utf-8", errors="ignore")
        eff_ip = self._effective_ip()
        auth_hdr = self.headers.get("Authorization")
        is_unauth = any(act in req_text for act in UNAUTHENTICATED_ACTIONS)

        if not is_unauth:
            ws_ok = verify_ws_security(req_text, self.app_cfg.onvif_user, self.app_cfg.onvif_password)
            if ws_ok is False:
                fault = soap_fault("Sender", "Not authorized").encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/soap+xml; charset=utf-8")
                self.send_header("Content-Length", str(len(fault)))
                self.end_headers()
                self.wfile.write(fault)
                return
            if ws_ok is None:
                http_ok = verify_http_auth(auth_hdr, "POST", self.app_cfg.onvif_user, self.app_cfg.onvif_password)
                if not http_ok:
                    self._send_digest_challenge()
                    return

        xml_resp = build_onvif_soap_response(
            req_text,
            eff_ip,
            self.channel.onvif_port,
            self.app_cfg.rtsp_port,
            self.channel,
            width=self.app_cfg.width,
            height=self.app_cfg.height,
            fps=self.app_cfg.fps,
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/soap+xml; charset=utf-8")
        self.send_header("Content-Length", str(len(xml_resp)))
        self.end_headers()
        self.wfile.write(xml_resp)


class ONVIFChannelServer:
    def __init__(self, app_cfg: AppConfig, channel: ChannelConfig) -> None:
        self.app_cfg = app_cfg
        self.channel = channel
        self.host_ip = app_cfg.advertise_host or detect_local_ip()
        os.makedirs(app_cfg.runtime_dir, exist_ok=True)
        cache_path = os.path.join(app_cfg.runtime_dir, f"standby_ch{channel.channel_id}.jpg")
        self.multiplexer = FrameMultiplexer(
            idle_label=channel.idle_label,
            width=app_cfg.width,
            height=app_cfg.height,
            standby_cache_path=cache_path,
        )
        self._running = False
        self._http_server: Optional[ThreadingHTTPServer] = None
        self._audio_pipe_w: Optional[int] = None

    def start(self, enable_rtsp_push: bool = True, bind_host: str = "0.0.0.0") -> None:
        self._running = True
        handler_cls = type(
            f"BoundONVIFHandler_CH{self.channel.channel_id}",
            (ONVIFRequestHandler,),
            {
                "multiplexer": self.multiplexer,
                "channel": self.channel,
                "app_cfg": self.app_cfg,
                "host_ip": self.host_ip,
                "digest_nonces": {},
            },
        )
        self._http_server = ThreadingHTTPServer((bind_host, self.channel.onvif_port), handler_cls)
        threading.Thread(target=self._http_server.serve_forever, daemon=True).start()
        if enable_rtsp_push:
            if self.channel.audio_udp_port > 0:
                threading.Thread(target=self._audio_pacer_loop, daemon=True).start()
            threading.Thread(target=self._ffmpeg_rtsp_loop, daemon=True).start()

    def stop(self) -> None:
        self._running = False
        if self._http_server:
            self._http_server.shutdown()
            self._http_server.server_close()

    def _audio_pacer_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", self.channel.audio_udp_port))
            sock.setblocking(False)
        except Exception:
            return
        q: "collections.deque[bytes]" = collections.deque(maxlen=16)
        silence_50ms = b"\x00" * 1600
        next_tick = time.monotonic()
        while self._running:
            while True:
                try:
                    pkt, _ = sock.recvfrom(4096)
                    if len(pkt) == 1600:
                        q.append(pkt)
                    elif len(pkt) > 0:
                        q.append(pkt[:1600].ljust(1600, b"\x00"))
                except Exception:
                    break
            now = time.monotonic()
            if now < next_tick:
                time.sleep(min(0.015, next_tick - now))
                continue
            next_tick += 0.050
            if (now - next_tick) > 0.250:
                next_tick = now + 0.050
            chunk = q.popleft() if q else silence_50ms
            wfd = self._audio_pipe_w
            if wfd is not None:
                try:
                    os.write(wfd, chunk)
                except Exception:
                    pass

    def _build_ffmpeg_cmd(self, rtsp_target: str, use_vaapi: bool, audio_r_fd: Optional[int] = None) -> List[str]:
        w, h, fps = self.app_cfg.width, self.app_cfg.height, self.app_cfg.fps
        base_in = ["ffmpeg", "-hide_banner", "-loglevel", "warning"]
        if use_vaapi:
            base_in += ["-vaapi_device", self.app_cfg.vaapi_device]
        base_in += [
            "-thread_queue_size",
            "64",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{w}x{h}",
            "-r",
            str(fps),
            "-i",
            "pipe:0",
        ]
        if audio_r_fd is not None:
            base_in += ["-thread_queue_size", "256", "-f", "s16le", "-ar", "16000", "-ac", "1", "-i", f"pipe:{audio_r_fd}"]

        if use_vaapi:
            enc = [
                "-map",
                "0:v:0",
                "-vf",
                "format=nv12,hwupload",
                "-c:v",
                "h264_vaapi",
                "-profile:v",
                "main",
                "-b:v",
                "1800k",
                "-maxrate",
                "3000k",
                "-bufsize",
                "6000k",
                "-g",
                str(fps * 3),
            ]
        else:
            enc = [
                "-map",
                "0:v:0",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-tune",
                "zerolatency",
                "-pix_fmt",
                "yuv420p",
                "-profile:v",
                "main",
                "-crf",
                "21",
                "-maxrate",
                "3000k",
                "-bufsize",
                "6000k",
                "-g",
                str(fps * 3),
                "-keyint_min",
                str(fps),
                "-sc_threshold",
                "0",
            ]
        if audio_r_fd is not None:
            enc += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "64k", "-ar", "16000", "-ac", "1"]
        return base_in + enc + ["-f", "rtsp", "-rtsp_transport", "tcp", rtsp_target]

    def _ffmpeg_rtsp_loop(self) -> None:
        rtsp_target = f"rtsp://{self.app_cfg.rtsp_host}:{self.app_cfg.rtsp_port}/{self.channel.rtsp_path}"
        vaapi_ok = bool(self.app_cfg.vaapi_device and os.path.exists(self.app_cfg.vaapi_device))
        interval = 1.0 / max(1, self.app_cfg.fps)
        while self._running:
            audio_r: Optional[int] = None
            audio_w: Optional[int] = None
            pass_fds: Tuple[int, ...] = ()
            if self.channel.audio_udp_port > 0:
                audio_r, audio_w = os.pipe()
                self._audio_pipe_w = audio_w
                pass_fds = (audio_r,)

            cmd = self._build_ffmpeg_cmd(rtsp_target, use_vaapi=vaapi_ok, audio_r_fd=audio_r)
            started_at = time.monotonic()
            frames_written = 0
            proc = None
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, pass_fds=pass_fds)
                if audio_r is not None:
                    os.close(audio_r)
                    audio_r = None
                while self._running and proc.poll() is None:
                    t0 = time.monotonic()
                    raw_rgb = self.multiplexer.render_frame_rgb()
                    if proc.stdin:
                        proc.stdin.write(raw_rgb)
                        proc.stdin.flush()
                        frames_written += 1
                    elapsed = time.monotonic() - t0
                    if elapsed < interval:
                        time.sleep(interval - elapsed)
            except Exception:
                pass
            finally:
                self._audio_pipe_w = None
                for fd in (audio_r, audio_w):
                    if fd is not None:
                        try:
                            os.close(fd)
                        except Exception:
                            pass
                if proc and proc.poll() is None:
                    try:
                        proc.kill()
                        proc.wait(timeout=2)
                    except Exception:
                        pass
            if vaapi_ok and frames_written < 5 and (time.monotonic() - started_at) < 4.0:
                vaapi_ok = False
            time.sleep(1.5)
