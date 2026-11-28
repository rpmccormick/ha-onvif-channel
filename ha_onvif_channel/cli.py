"""CLI Entrypoint for ha-onvif-channel."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from typing import List

from .config import load_config
from .feeder import ChannelFeeder
from .hud import render_ha_telemetry_hud, render_weather_radar_hud
from .multiplexer import ONVIFChannelServer
from .webrtc_burst import capture_webrtc_to_mux


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, args.env_file)
    servers: List[ONVIFChannelServer] = []
    feeders: List[ChannelFeeder] = []

    for ch in cfg.channels:
        srv = ONVIFChannelServer(cfg, ch)
        srv.start(enable_rtsp_push=not args.no_rtsp, bind_host=args.bind)
        servers.append(srv)

        feeder = ChannelFeeder(cfg, ch, srv)
        feeder.start()
        feeders.append(feeder)

        print(
            f"[ha-onvif-channel CH{ch.channel_id}] {ch.name} (base={ch.base_mode.type}, bursts={len(ch.bursts)}) -> "
            f"ONVIF http://{srv.host_ip}:{ch.onvif_port}/onvif/device_service | "
            f"RTSP rtsp://{srv.host_ip}:{cfg.rtsp_port}/{ch.rtsp_path}",
            flush=True,
        )

    print(f"[ha-onvif-channel] Serving {len(servers)} channel(s). Press Ctrl+C to stop.", flush=True)
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        for f in feeders:
            f.stop()
        for s in servers:
            s.stop()
    return 0


def cmd_burst(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, args.env_file)
    if not cfg.ha_token:
        print("Error: Missing HA_TOKEN in environment or config.", file=sys.stderr)
        return 1
    frames = asyncio.run(
        capture_webrtc_to_mux(
            ha_url=cfg.ha_url,
            ha_token=cfg.ha_token,
            entity_id=args.entity,
            label=args.label,
            mux_port=args.port,
            duration_sec=args.duration,
            source=args.source,
            width=cfg.width,
            height=cfg.height,
            snapshot_out=args.snapshot_out,
        )
    )
    print(json.dumps({"ok": frames > 0, "entity": args.entity, "frames": frames}))
    return 0 if frames > 0 else 1


def cmd_render_test(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, args.env_file)
    os.makedirs(args.out_dir, exist_ok=True)
    outputs = []
    for ch in cfg.channels:
        out_path = os.path.join(args.out_dir, f"ch{ch.channel_id}_{ch.base_mode.type}.jpg")
        if ch.base_mode.type == "weather_radar":
            jpg = render_weather_radar_hud(cfg, ch, allow_network=not args.offline)
        elif ch.base_mode.type == "ha_telemetry":
            jpg = render_ha_telemetry_hud(cfg, ch, allow_network=not args.offline)
        else:
            srv = ONVIFChannelServer(cfg, ch)
            jpg = srv.multiplexer.get_snapshot_jpeg()
        with open(out_path, "wb") as wf:
            wf.write(jpg)
        outputs.append({"channel": ch.channel_id, "mode": ch.base_mode.type, "path": out_path, "bytes": len(jpg)})
    print(json.dumps({"rendered": outputs}, indent=2))
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(
        prog="ha-onvif-channel",
        description="Home Assistant Local Broadcast ONVIF/RTSP Channel Multiplexer",
    )
    ap.add_argument("--env-file", default=".env", help="Path to .env file (default: .env)")
    sub = ap.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Run the multi-channel ONVIF + RTSP broadcast multiplexer")
    p_serve.add_argument("--config", default="config.yaml", help="Path to YAML config")
    p_serve.add_argument("--bind", default="0.0.0.0", help="HTTP/ONVIF listen address")
    p_serve.add_argument("--no-rtsp", action="store_true", help="Disable outbound ffmpeg RTSP publisher (HTTP/ONVIF only)")
    p_serve.set_defaults(func=cmd_serve)

    p_burst = sub.add_parser("burst", help="Trigger an on-demand Home Assistant WebRTC camera burst into a channel")
    p_burst.add_argument("--config", default="config.yaml", help="Path to YAML config")
    p_burst.add_argument("--entity", required=True, help="Home Assistant camera.* entity_id")
    p_burst.add_argument("--label", default="MOTION ALERT", help="Banner overlay text")
    p_burst.add_argument("--port", type=int, default=8085, help="Target channel ONVIF HTTP port")
    p_burst.add_argument("--duration", type=float, default=25.0, help="Burst duration in seconds")
    p_burst.add_argument("--source", default="webrtc", help="Source priority slot")
    p_burst.add_argument("--snapshot-out", default="", help="Optional path to save best JPEG snapshot")
    p_burst.set_defaults(func=cmd_burst)

    p_render = sub.add_parser("render-test", help="Render sample JPEG HUD frames for all configured channels")
    p_render.add_argument("--config", default="config.yaml.example", help="Path to YAML config")
    p_render.add_argument("--out-dir", default="./runtime/preview", help="Directory for preview JPEGs")
    p_render.add_argument("--offline", action="store_true", help="Render without external HTTP calls")
    p_render.set_defaults(func=cmd_render_test)

    args = ap.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
