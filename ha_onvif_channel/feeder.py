"""Background Channel Orchestrator: Base Programming + Battery-Safe Motion Burst Watchers."""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import subprocess
import threading
import time
import urllib.request
from typing import Dict, List, Optional, Tuple

from .config import AppConfig, BurstTriggerConfig, ChannelConfig
from .hud import ha_get_json, render_ha_telemetry_hud, render_weather_radar_hud
from .multiplexer import ONVIFChannelServer
from .webrtc_burst import capture_webrtc_to_mux

HIGH_PRIORITY_SOURCES = ("override", "burst", "webrtc", "rtsp_burst", "snapshot_burst")


def _parse_ha_event_epoch(state_obj: Optional[Dict]) -> float:
    if not state_obj:
        return 0.0
    raw_state = str(state_obj.get("state") or "").strip()
    if not raw_state or raw_state.lower() in ("unknown", "unavailable", "none", "off", "idle", "clear"):
        return 0.0
    if raw_state.lower() in ("on", "detected", "motion"):
        raw_ts = str(state_obj.get("last_changed") or "")
    else:
        raw_ts = raw_state
    try:
        return datetime.datetime.fromisoformat(raw_ts.replace("Z", "+00:00")).timestamp()
    except Exception:
        try:
            return datetime.datetime.fromisoformat(str(state_obj.get("last_changed") or "").replace("Z", "+00:00")).timestamp()
        except Exception:
            return 0.0


class ChannelFeeder:
    """Drives a channel's Base Mode ('Regular Programming') and Home Assistant Motion Bursts."""

    def __init__(self, app_cfg: AppConfig, channel: ChannelConfig, server: ONVIFChannelServer) -> None:
        self.app_cfg = app_cfg
        self.channel = channel
        self.server = server
        self._running = False
        self._meta_path = os.path.join(app_cfg.runtime_dir, f"ch{channel.channel_id}_last_motion.json")

    def start(self) -> None:
        self._running = True
        bm_type = self.channel.base_mode.type.lower()
        if bm_type in ("weather_radar", "ha_telemetry"):
            threading.Thread(target=self._hud_loop, name=f"CH{self.channel.channel_id}-HUD", daemon=True).start()
        elif bm_type == "base_camera":
            threading.Thread(target=self._base_camera_loop, name=f"CH{self.channel.channel_id}-BaseCam", daemon=True).start()

        if self.channel.bursts:
            threading.Thread(target=self._burst_watcher_loop, name=f"CH{self.channel.channel_id}-BurstWatch", daemon=True).start()

    def stop(self) -> None:
        self._running = False

    def _load_last_motion(self) -> Tuple[Optional[float], str]:
        try:
            if os.path.isfile(self._meta_path):
                with open(self._meta_path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
                    return float(data.get("ts") or 0.0), str(data.get("label") or "")
        except Exception:
            pass
        return None, ""

    def _save_last_motion(self, label: str) -> None:
        try:
            os.makedirs(os.path.dirname(self._meta_path), exist_ok=True)
            with open(self._meta_path, "w", encoding="utf-8") as handle:
                json.dump({"ts": time.time(), "label": label}, handle)
        except Exception:
            pass

    def _refresh_hud_once(self) -> None:
        ts, src_lbl = self._load_last_motion()
        bm_type = self.channel.base_mode.type.lower()
        if bm_type == "weather_radar":
            jpg = render_weather_radar_hud(self.app_cfg, self.channel, last_motion_ts=ts, last_motion_source=src_lbl)
            self.server.multiplexer.set_standby_jpeg(jpg, label="__raw__")
        elif bm_type == "ha_telemetry":
            jpg = render_ha_telemetry_hud(self.app_cfg, self.channel, last_motion_ts=ts, last_motion_source=src_lbl)
            self.server.multiplexer.set_standby_jpeg(jpg, label="__raw__")

    def _hud_loop(self) -> None:
        refresh = max(15.0, float(self.channel.base_mode.refresh_sec or 60.0))
        while self._running:
            try:
                self._refresh_hud_once()
            except Exception:
                pass
            time.sleep(refresh)

    def _is_preempted(self) -> bool:
        src, _ = self.server.multiplexer.get_active_source_and_frame()
        return src in HIGH_PRIORITY_SOURCES

    def _base_camera_loop(self) -> None:
        bm = self.channel.base_mode
        w, h = self.app_cfg.width, self.app_cfg.height
        while self._running:
            if self._is_preempted():
                time.sleep(1.5)
                continue

            if bm.camera_kind == "snapshot" and bm.stream_url:
                try:
                    req = urllib.request.Request(bm.stream_url, headers={"User-Agent": "ha-onvif-channel/0.1"})
                    with urllib.request.urlopen(req, timeout=4.0) as resp:
                        jpg = resp.read()
                    overlay = self._build_overlay_banner()
                    self.server.multiplexer.push_jpeg("base", jpg, banner=overlay)
                except Exception:
                    pass
                time.sleep(1.0)
                continue

            cmd: List[str] = ["ffmpeg", "-hide_banner", "-loglevel", "error"]
            if bm.camera_kind == "v4l2":
                if not os.path.exists(bm.device):
                    time.sleep(8.0)
                    continue
                cmd += ["-f", "v4l2", "-framerate", "8", "-video_size", f"{w}x{h}", "-i", bm.device]
            elif bm.stream_url:
                if bm.stream_url.startswith("rtsp://"):
                    cmd += ["-rtsp_transport", "tcp"]
                cmd += ["-i", bm.stream_url]
            else:
                time.sleep(10.0)
                continue

            vf_parts = [f"fps=8,scale={w}:{h}"]
            if bm.video_filter:
                vf_parts.append(bm.video_filter)
            cmd += ["-vf", ",".join(vf_parts), "-q:v", "4", "-f", "image2pipe", "-vcodec", "mjpeg", "-"]

            proc = None
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=65536)
                buf = bytearray()
                overlay_txt = ""
                last_ov = 0.0
                while self._running and proc.poll() is None and proc.stdout is not None:
                    if self._is_preempted():
                        proc.terminate()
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
                        now_m = time.monotonic()
                        if (now_m - last_ov) >= 15.0:
                            last_ov = now_m
                            overlay_txt = self._build_overlay_banner()
                        self.server.multiplexer.push_jpeg("base", frame, banner=overlay_txt)
            except Exception:
                pass
            finally:
                if proc and proc.poll() is None:
                    try:
                        proc.kill()
                        proc.wait(timeout=2)
                    except Exception:
                        pass
            time.sleep(2.0)

    def _build_overlay_banner(self) -> str:
        bm = self.channel.base_mode
        if not bm.overlay_entity or not self.app_cfg.ha_token:
            return ""
        st = ha_get_json(self.app_cfg.ha_url, self.app_cfg.ha_token, f"/api/states/{bm.overlay_entity}")
        if not st:
            return ""
        val = st.get("state", "")
        unit = (st.get("attributes") or {}).get("unit_of_measurement", "")
        prefix = f"{bm.overlay_prefix}: " if bm.overlay_prefix else ""
        return f"{prefix}{val}{unit}".strip()

    def _execute_burst(self, burst: BurstTriggerConfig, is_ding: bool) -> None:
        banner = f"{burst.label} • RINGING" if is_ding else f"{burst.label} • MOTION"
        stype = burst.source_type

        if stype == "webrtc" and burst.camera_entity:
            snap_out = os.path.join(self.app_cfg.runtime_dir, f"last_{burst.key}.jpg")
            try:
                asyncio.run(
                    capture_webrtc_to_mux(
                        ha_url=self.app_cfg.ha_url,
                        ha_token=self.app_cfg.ha_token,
                        entity_id=burst.camera_entity,
                        label=banner,
                        mux_port=self.channel.onvif_port,
                        duration_sec=burst.duration_sec,
                        source="webrtc",
                        width=self.app_cfg.width,
                        height=self.app_cfg.height,
                        snapshot_out=snap_out,
                    )
                )
            except Exception as exc:
                print(f"[ha-onvif-channel] WebRTC burst error ({burst.key}): {exc}", flush=True)
        elif stype == "rtsp" and burst.stream_url:
            self.server.multiplexer.start_stream_splash(
                burst.stream_url,
                duration_sec=burst.duration_sec,
                label=banner,
                source="rtsp_burst",
            )
            time.sleep(min(60.0, burst.duration_sec))
        elif stype == "snapshot" and burst.snapshot_url:
            t_end = time.monotonic() + max(3.0, min(90.0, burst.duration_sec))
            interval = 1.0 / max(0.25, burst.fps)
            while self._running and time.monotonic() < t_end:
                try:
                    req = urllib.request.Request(burst.snapshot_url, headers={"User-Agent": "ha-onvif-channel/0.1"})
                    with urllib.request.urlopen(req, timeout=3.5) as resp:
                        jpg = resp.read()
                    self.server.multiplexer.push_jpeg("snapshot_burst", jpg, banner=banner)
                except Exception:
                    pass
                time.sleep(interval)

        self._save_last_motion(burst.label)
        try:
            self._refresh_hud_once()
        except Exception:
            pass

    def _burst_watcher_loop(self) -> None:
        last_event_epoch: Dict[str, float] = {}
        last_burst_mono: Dict[str, float] = {}
        initialized = False

        while self._running:
            if not self.app_cfg.ha_token:
                time.sleep(8.0)
                continue

            now_wall = time.time()
            now_mono = time.monotonic()

            for burst in self.channel.bursts:
                newest_ts = 0.0
                is_ding = False

                if burst.ding_entity:
                    st_d = ha_get_json(self.app_cfg.ha_url, self.app_cfg.ha_token, f"/api/states/{burst.ding_entity}")
                    dts = _parse_ha_event_epoch(st_d)
                    if dts > newest_ts:
                        newest_ts = dts
                        if dts > last_event_epoch.get(f"{burst.key}:ding", 0.0):
                            is_ding = True
                            last_event_epoch[f"{burst.key}:ding"] = dts

                for trig_ent in burst.trigger_entities:
                    st_m = ha_get_json(self.app_cfg.ha_url, self.app_cfg.ha_token, f"/api/states/{trig_ent}")
                    mts = _parse_ha_event_epoch(st_m)
                    if mts > newest_ts:
                        newest_ts = mts

                prev_ts = last_event_epoch.get(burst.key, 0.0)
                if not initialized:
                    if newest_ts > 0:
                        last_event_epoch[burst.key] = newest_ts
                    continue

                if newest_ts > prev_ts:
                    last_event_epoch[burst.key] = newest_ts
                    # Reject stale event timestamps (>90s old) replayed across Home Assistant restarts
                    if (now_wall - newest_ts) <= 90.0:
                        cd = burst.ding_cooldown_sec if is_ding else burst.cooldown_sec
                        if (now_mono - last_burst_mono.get(burst.key, -9999.0)) >= cd:
                            last_burst_mono[burst.key] = now_mono
                            self._execute_burst(burst, is_ding=is_ding)

            initialized = True
            time.sleep(3.0)
