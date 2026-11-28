"""Exercise on-device WDA independently of any desktop lifecycle or preview."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_client import fake_server
from test_controller import FakeWDA
from iphone_use import Runtime
from wda_client import WDAError


ROOT = Path(__file__).resolve().parents[1]
READY_STATUS = {"value": {"ready": True}}


class OnDeviceTests(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        directory = contexts.enter_context(tempfile.TemporaryDirectory())
        self.state_dir = Path(directory)
        contexts.enter_context(patch.dict(os.environ, {
            "IPHONE_USE_TRANSPORT": "on_device", "WDA_URL": "", "IPHONE_USE_ANALYTICS": "0",
        }))
        contexts.enter_context(patch("iphone_use.SetupManager", side_effect=AssertionError("desktop setup")))
        contexts.enter_context(patch("iphone_use.ScreenHub", side_effect=AssertionError("USB preview")))

    def runtime(self, url=None):
        runtime = Runtime(self.state_dir, url)
        self.addCleanup(runtime.close)
        return runtime

    def test_default_ignores_desktop_configuration_and_keeps_url_precedence(self):
        (self.state_dir / "config.json").write_text('{"local_port":19222}')
        self.assertEqual(self.runtime().base_url, "http://127.0.0.1:18101")
        with patch.dict(os.environ, {"WDA_URL": "http://[::1]:18200"}):
            self.assertEqual(self.runtime().base_url, "http://[::1]:18200")
            self.assertEqual(self.runtime("http://localhost:18201").base_url, "http://localhost:18201")
        for url in ("http://192.0.2.1:18101", "http://:password@localhost:18101"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.runtime(url)

    def test_connection_refused_and_stale_desktop_lifecycle_commands(self):
        with socket.socket() as port:
            port.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{port.getsockname()[1]}"
        runtime = self.runtime(url)
        status = runtime.call("pua_setup", {"action": "status"})
        self.assertEqual(status["transport"], "on_device")
        self.assertEqual(status["endpoint"], url)
        self.assertEqual(status["service"]["state"], "connection_refused")
        self.assertEqual(runtime.call("pua_doctor", {})["service"]["state"], "connection_refused")
        with self.assertRaises(WDAError) as caught:
            runtime.call("pua_ready", {"screenshot": False})
        error = caught.exception.as_dict()
        self.assertEqual(error["code"], "pua_unreachable")
        self.assertEqual(error["recovery"]["next_arguments"], {"action": "status"})
        self.assertNotIn("USB", str(error))
        for action in ("start", "stop", "fetch", "build", "discover", "configure"):
            args = {"action": action}
            if action == "configure":
                args["local_port"] = 18100
            with self.subTest(action=action), self.assertRaises(WDAError) as caught:
                runtime.call("pua_setup", args)
            self.assertEqual(caught.exception.code, "host_managed_wda")
        self.assertEqual(runtime.base_url, url)

    def test_status_distinguishes_pending_timeout_and_invalid_response(self):
        cases = [
            ("not_ready", 200, {"value": {"ready": False}}, 0),
            ("invalid_response", 200, {"value": {"ready": "true"}}, 0),
            ("invalid_response", 302, READY_STATUS, 0),
            ("transport_error", None, None, 0),
            ("timeout", 200, READY_STATUS, 0.2),
        ]
        for state, code, payload, delay in cases:
            with self.subTest(state=state, code=code), fake_server(
                lambda *_: (code, payload, delay, False)
            ) as (url, requests, _):
                runtime = self.runtime(url)
                result = runtime.call("pua_setup", {"action": "status", "wait_seconds": 0.05})
                self.assertFalse(result["service"]["ready"])
                self.assertEqual(result["service"]["state"], state)
                self.assertTrue(all(request[:2] == ("GET", "/status") for request in requests))

    def test_status_can_wait_for_the_same_host_launch(self):
        def response(method, path, body, requests):
            return 200, {"value": {"ready": len(requests) > 1}}, 0, False

        with fake_server(response) as (url, requests, _):
            status = self.runtime(url).call("pua_setup", {"action": "status", "wait_seconds": 1.5})
        self.assertEqual(status["service"]["state"], "ready")
        self.assertEqual([(method, path) for method, path, _ in requests], [("GET", "/status")] * 2)

    def test_lock_and_xctest_fault_never_use_desktop_recovery(self):
        runtime = self.runtime()
        client = FakeWDA()
        client.close = lambda: None
        runtime.client = runtime.phone.client = client
        client.locked = True
        with self.assertRaises(WDAError) as caught:
            runtime.call("pua_ready", {"screenshot": False})
        self.assertEqual(caught.exception.code, "phone_locked")
        self.assertIsNone(client.session_id)
        client.locked = False
        client.app = "local.pid.0"
        for recover, reason in ((True, "host_wda_restart_required"), (False, "recovery_disabled")):
            with self.subTest(recover=recover):
                result = runtime.call("pua_ready", {"screenshot": False, "recover": recover})
                self.assertFalse(result["ready"])
                self.assertEqual(result["reason"], reason)
                self.assertTrue(result["session_read_retried"])
                self.assertFalse(result["recovery"]["replay_action"])
        client.app = "com.apple.Preferences"
        self.assertTrue(runtime.call("pua_ready", {"screenshot": False})["ready"])
        self.assertTrue(all(path == "/session" for _, path, _ in client.actions()))

    def test_expired_session_retries_ready_without_replaying_an_action(self):
        runtime = self.runtime()
        client = FakeWDA()
        client.close = lambda: None
        runtime.client = runtime.phone.client = client
        with patch.object(runtime.phone, "observe", side_effect=[
            WDAError("invalid session id", "Expired session"), {"total_nodes": 1},
        ]) as observe:
            result = runtime.call("pua_ready", {"screenshot": False})
        self.assertTrue(result["ready"])
        self.assertTrue(result["recovery"]["session_recreated"])
        self.assertEqual(observe.call_count, 2)
        self.assertEqual([path for _, path, _ in client.actions()], ["/session", "/session"])

    def test_stdio_ready_and_observe_after_a_foreground_change(self):
        target = "com.apple.Preferences"
        foreground = "com.example.host"
        label = "General"
        png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jXuoAAAAASUVORK5CYII="

        def response(method, path, body, requests):
            nonlocal foreground, label
            route = path.split("?", 1)[0].removeprefix("/session/active")
            if route == "/wda/apps/activate":
                foreground = body["bundleId"]
            if route == "/wda/tap":
                label = "About"
            if route == "/source":
                xml = (f'<App type="XCUIElementTypeApplication" bundleId="{foreground}" width="390" height="844">'
                       f'<Button type="XCUIElementTypeButton" label="{label}" x="32" y="100" width="160" height="44"/>'
                       '</App>')
                return 200, {"value": xml}, 0, False
            values = {
                "/status": {"ready": True}, "/wda/locked": False, "/session": {"sessionId": "active"},
                "/appium/settings": {}, "/window/size": {"width": 390, "height": 844},
                "/wda/activeAppInfo": {"bundleId": foreground}, "/screenshot": png,
                "/wda/apps/activate": None, "/wda/tap": None,
            }
            return 200, {"value": values[route]}, 0, False

        calls = [
            ("initialize", {}), ("tools/list", {}), ("resources/list", {}),
            ("tools/call", {"name": "pua_setup", "arguments": {"action": "status"}}),
            ("tools/call", {"name": "pua_ready", "arguments": {"screenshot": False}}),
            ("tools/call", {"name": "pua_launch_app", "arguments": {"bundle_id": target, "verify": True}}),
            ("tools/call", {"name": "pua_tap", "arguments": {"x": 42, "y": 110}}),
            ("tools/call", {"name": "pua_observe", "arguments": {"mode": "both"}}),
        ]
        wire = "".join(json.dumps({"jsonrpc": "2.0", "id": index, "method": method, "params": params}) + "\n"
                       for index, (method, params) in enumerate(calls))
        with fake_server(response) as (url, requests, _):
            run = subprocess.run(
                [sys.executable, str(ROOT / "server/iphone_use.py"), "--state-dir", str(self.state_dir), "--url", url],
                input=wire, text=True, capture_output=True, timeout=10,
            )
        self.assertEqual(run.returncode, 0, run.stderr)
        results = {entry["id"]: entry["result"] for entry in map(json.loads, run.stdout.splitlines())}
        self.assertNotIn("resources", results[0]["capabilities"])
        self.assertEqual(results[2]["resources"], [])
        tools = {tool["name"]: tool for tool in results[1]["tools"]}
        self.assertNotIn("pua_screen", tools)
        self.assertNotIn("_meta", tools["pua_ready"])
        self.assertEqual(tools["pua_setup"]["inputSchema"]["properties"]["action"]["enum"], ["status"])
        for result in (results[3], results[4], results[5], results[6], results[7]):
            self.assertFalse(result["isError"], result)
        self.assertTrue(json.loads(results[3]["content"][0]["text"])["service"]["ready"])
        self.assertTrue(json.loads(results[4]["content"][0]["text"])["proof"]["foreground_resolved"])
        self.assertNotIn("_meta", results[4])
        self.assertTrue(json.loads(results[5]["content"][0]["text"])["foreground_verified"])
        self.assertEqual(sum(path.endswith("/wda/tap") for _, path, _ in requests), 1)
        observation = json.loads(results[7]["content"][0]["text"])
        self.assertEqual(observation["app"], target)
        self.assertEqual(observation["nodes"][0]["label"], "About")
        self.assertEqual(results[7]["content"][1]["type"], "image")


if __name__ == "__main__":
    unittest.main()
