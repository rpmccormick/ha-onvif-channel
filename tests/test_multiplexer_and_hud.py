"""Unit & integration tests for ha-onvif-channel."""

from __future__ import annotations

import base64
import hashlib
import os
import tempfile
import unittest
import urllib.request

from ha_onvif_channel.config import load_config
from ha_onvif_channel.hud import render_ha_telemetry_hud, render_weather_radar_hud
from ha_onvif_channel.multiplexer import (
    FrameMultiplexer,
    ONVIFChannelServer,
    build_onvif_soap_response,
    verify_http_auth,
    verify_ws_security,
)


class TestHaOnvifChannel(unittest.TestCase):
    def test_config_example_loads_and_expands_env(self) -> None:
        os.environ["ONVIF_USER"] = "testuser"
        os.environ["ONVIF_PASSWORD"] = "testpass123"
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cfg = load_config(os.path.join(repo_root, "config.yaml.example"), dotenv_path="")
        self.assertEqual(cfg.onvif_user, "testuser")
        self.assertEqual(cfg.onvif_password, "testpass123")
        self.assertEqual(len(cfg.channels), 3)
        self.assertEqual(cfg.channels[0].base_mode.type, "weather_radar")
        self.assertEqual(cfg.channels[1].base_mode.type, "ha_telemetry")
        self.assertEqual(cfg.channels[2].base_mode.type, "base_camera")

    def test_hud_renderers_offline_produce_valid_jpegs(self) -> None:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = load_config(os.path.join(repo_root, "config.yaml.example"), dotenv_path="")
            cfg.runtime_dir = tmpdir
            jpg_wx = render_weather_radar_hud(cfg, cfg.channels[0], allow_network=False)
            self.assertTrue(jpg_wx.startswith(b"\xff\xd8") and jpg_wx.endswith(b"\xff\xd9"))
            self.assertGreater(len(jpg_wx), 4000)

            jpg_ha = render_ha_telemetry_hud(cfg, cfg.channels[1], allow_network=False)
            self.assertTrue(jpg_ha.startswith(b"\xff\xd8") and jpg_ha.endswith(b"\xff\xd9"))
            self.assertGreater(len(jpg_ha), 4000)

    def test_multiplexer_priority_and_splash(self) -> None:
        mux = FrameMultiplexer("CH1 Standby", width=640, height=360)
        src0, frm0 = mux.get_active_source_and_frame()
        self.assertEqual(src0, "standby")
        self.assertIsNone(frm0)

        card = mux.build_breaking_title_card("FRONT DOOR MOTION")
        mux.push_jpeg("base", card)
        src1, _ = mux.get_active_source_and_frame()
        self.assertEqual(src1, "base")

        # Higher-priority webrtc burst preempts base camera
        mux.push_jpeg("webrtc", card, banner="RING FRONT DOOR")
        src2, _ = mux.get_active_source_and_frame()
        self.assertEqual(src2, "webrtc")

    def test_onvif_auth_and_live_http_endpoints(self) -> None:
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg = load_config(os.path.join(repo_root, "config.yaml.example"), dotenv_path="")
            cfg.runtime_dir = tmpdir
            cfg.onvif_user = "admin"
            cfg.onvif_password = "secret-password"
            ch = cfg.channels[0]
            ch.onvif_port = 18985

            # Test WS-Security PasswordDigest verification
            nonce_b = b"1234567890abcdef"
            nonce_b64 = base64.b64encode(nonce_b).decode("ascii")
            created = "2026-11-28T00:00:00Z"
            digest = base64.b64encode(
                hashlib.sha1(nonce_b + created.encode() + b"secret-password").digest()
            ).decode("ascii")
            soap = (
                f"<Security><UsernameToken><Username>admin</Username>"
                f"<Password>{digest}</Password><Nonce>{nonce_b64}</Nonce>"
                f"<Created>{created}</Created></UsernameToken></Security><GetProfiles/>"
            )
            self.assertTrue(verify_ws_security(soap, "admin", "secret-password"))
            self.assertFalse(verify_ws_security(soap, "admin", "wrong"))

            # Test HTTP Basic verification
            b64_cred = base64.b64encode(b"admin:secret-password").decode("ascii")
            self.assertTrue(verify_http_auth(f"Basic {b64_cred}", "POST", "admin", "secret-password"))

            # Test SOAP XML builder
            xml = build_onvif_soap_response("GetStreamUri", "203.0.113.10", 18985, 8554, ch)
            self.assertIn("rtsp://203.0.113.10:8554/ch1", xml)

            # Spin up live loopback HTTP/ONVIF server without ffmpeg RTSP push
            srv = ONVIFChannelServer(cfg, ch)
            srv.start(enable_rtsp_push=False, bind_host="127.0.0.1")
            try:
                with urllib.request.urlopen("http://127.0.0.1:18985/api/status", timeout=2.0) as r:
                    self.assertEqual(r.status, 200)
                with urllib.request.urlopen("http://127.0.0.1:18985/snapshot.jpg", timeout=2.0) as r:
                    snap = r.read()
                    self.assertTrue(snap.startswith(b"\xff\xd8"))
            finally:
                srv.stop()


if __name__ == "__main__":
    unittest.main()
