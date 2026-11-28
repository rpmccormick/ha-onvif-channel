"""Headless Home Assistant WebRTC Camera Burst Client (Ring / SimpliSafe SimpliRTC / Nest)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import time
import urllib.request
from typing import Dict, List, Optional


def _post_mux(url: str, jpeg_bytes: bytes, headers: Dict[str, str]) -> bool:
    req = urllib.request.Request(url, data=jpeg_bytes, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            return resp.status == 200
    except Exception:
        return False


async def capture_webrtc_to_mux(
    ha_url: str,
    ha_token: str,
    entity_id: str,
    label: str,
    mux_port: int,
    duration_sec: float = 25.0,
    source: str = "webrtc",
    width: int = 1280,
    height: int = 720,
    snapshot_out: str = "",
) -> int:
    """
    Connects on-demand to any Home Assistant WebRTC camera entity (including $0-plan Ring via
    ring-mqtt, SimpliSafe via HACS SimpliRTC, Google Nest, or go2rtc), pushes 10 FPS JPEG frames
    with a timestamped motion banner into the channel multiplexer, and cleanly closes WebRTC
    after `duration_sec` to preserve camera battery.
    """
    try:
        import websockets
        from aiortc import (
            RTCBundlePolicy,
            RTCConfiguration,
            RTCIceServer,
            RTCPeerConnection,
            RTCSessionDescription,
        )
        from aiortc.sdp import candidate_from_sdp
    except ImportError as exc:
        raise RuntimeError(
            "WebRTC burst requires `aiortc` and `websockets` (`pip install 'ha-onvif-channel[webrtc]'`)."
        ) from exc

    ws_url = ha_url.rstrip("/").replace("http://", "ws://").replace("https://", "wss://") + "/api/websocket"
    dur = max(5.0, min(60.0, float(duration_sec)))
    frame_url = f"http://127.0.0.1:{mux_port}/api/frame/{source}"
    splash_url = f"http://127.0.0.1:{mux_port}/api/splash"

    # Immediately post a short Breaking News title slate while ICE/WebRTC negotiates
    await asyncio.to_thread(
        _post_mux,
        splash_url,
        json.dumps({"label": label, "duration_sec": 4.0, "source": source}).encode("utf-8"),
        {"Content-Type": "application/json"},
    )

    frames_pushed = 0
    best_jpeg: Optional[bytes] = None
    stream_t0: Optional[float] = None
    pc = None

    try:
        async with websockets.connect(ws_url, max_size=None) as ws:
            await asyncio.wait_for(ws.recv(), timeout=5.0)
            await ws.send(json.dumps({"type": "auth", "access_token": ha_token}))
            auth_res = json.loads(await asyncio.wait_for(ws.recv(), timeout=5.0))
            if auth_res.get("type") != "auth_ok":
                return 0

            # Request ICE / STUN / TURN client configuration first (required by SimpliRTC & HA 2024.11+)
            await ws.send(json.dumps({"id": 1, "type": "camera/webrtc/get_client_config", "entity_id": entity_id}))
            cfg_msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=15.0))
            ice_servers: List[RTCIceServer] = []
            for srv in (((cfg_msg.get("result") or {}).get("configuration") or {}).get("iceServers") or []):
                urls = srv.get("urls")
                if urls:
                    ice_servers.append(
                        RTCIceServer(
                            urls=urls if isinstance(urls, list) else [urls],
                            username=srv.get("username") or None,
                            credential=srv.get("credential") or None,
                        )
                    )

            pc = RTCPeerConnection(
                configuration=RTCConfiguration(
                    iceServers=ice_servers,
                    bundlePolicy=RTCBundlePolicy.MAX_BUNDLE,
                )
            )
            done_evt = asyncio.Event()

            @pc.on("track")
            def on_track(track) -> None:
                if track.kind != "video":
                    return

                async def _reader() -> None:
                    nonlocal frames_pushed, best_jpeg, stream_t0
                    last_push = 0.0
                    try:
                        while not done_evt.is_set():
                            frame = await asyncio.wait_for(track.recv(), timeout=14.0)
                            now_m = time.monotonic()
                            if stream_t0 is None:
                                stream_t0 = now_m
                            if (now_m - stream_t0) >= dur:
                                done_evt.set()
                                break
                            if (now_m - last_push) < 0.092:
                                continue
                            last_push = now_m
                            pil_img = frame.to_image()
                            if pil_img.size != (width, height):
                                pil_img = pil_img.resize((width, height))
                            buf = io.BytesIO()
                            pil_img.save(buf, format="JPEG", quality=85)
                            jpg = buf.getvalue()
                            if frames_pushed == 5 or best_jpeg is None:
                                best_jpeg = jpg
                            await asyncio.to_thread(
                                _post_mux,
                                frame_url,
                                jpg,
                                {"Content-Type": "image/jpeg", "X-Frame-Banner": label},
                            )
                            frames_pushed += 1
                    except Exception:
                        done_evt.set()

                asyncio.create_task(_reader())

            # Audio-then-video recvonly ordering ensures strict m-line compatibility across Ring & SimpliSafe
            pc.addTransceiver("audio", direction="recvonly")
            pc.addTransceiver("video", direction="recvonly")
            offer = await pc.createOffer()
            await pc.setLocalDescription(offer)

            await ws.send(
                json.dumps(
                    {
                        "id": 2,
                        "type": "camera/webrtc/offer",
                        "entity_id": entity_id,
                        "offer": pc.localDescription.sdp,
                    }
                )
            )

            hard_deadline = time.monotonic() + dur + 16.0
            while not done_evt.is_set() and time.monotonic() < hard_deadline:
                if stream_t0 is not None and (time.monotonic() - stream_t0) >= dur:
                    break
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                    msg = json.loads(raw)
                    if msg.get("type") == "event":
                        ev = msg.get("event") or {}
                        et = ev.get("type")
                        if et == "answer" and ev.get("answer"):
                            await pc.setRemoteDescription(RTCSessionDescription(sdp=ev["answer"], type="answer"))
                        elif et == "candidate":
                            cdict = ev.get("candidate") or {}
                            cstr = str(cdict.get("candidate") or "").strip()
                            if cstr:
                                raw_c = cstr[len("candidate:") :] if cstr.startswith("candidate:") else cstr
                                cand = candidate_from_sdp(raw_c)
                                cand.sdpMid = cdict.get("sdpMid")
                                cand.sdpMLineIndex = cdict.get("sdpMLineIndex")
                                await pc.addIceCandidate(cand)
                            else:
                                await pc.addIceCandidate(None)
                        elif et == "error":
                            break
                except asyncio.TimeoutError:
                    pass
    finally:
        if pc is not None:
            try:
                await pc.close()
            except Exception:
                pass

    if best_jpeg and snapshot_out:
        try:
            os.makedirs(os.path.dirname(snapshot_out), exist_ok=True)
            with open(snapshot_out, "wb") as wf:
                wf.write(best_jpeg)
        except Exception:
            pass

    elapsed_stream = (time.monotonic() - stream_t0) if stream_t0 else 0.0
    if best_jpeg and elapsed_stream < (dur - 2.0):
        rem_hold = max(4.0, dur - elapsed_stream)
        await asyncio.to_thread(
            _post_mux,
            splash_url,
            best_jpeg,
            {
                "Content-Type": "image/jpeg",
                "X-Splash-Label": f"{label} (SNAPSHOT HOLD)",
                "X-Splash-Duration": f"{rem_hold:.1f}",
                "X-Splash-Source": source,
            },
        )

    return frames_pushed
