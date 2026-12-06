#!/usr/bin/env python3
"""Integration tests for the simulator-only Management AF_UNIX endpoint."""

import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
MOCK = ROOT / "dev/simulator/mock_management.py"
ROUTE = "/fre3nder/api/v1/system/details"


class SimulatorManagementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sock_path = Path(self.tmp.name) / "management.sock"
        self.process = subprocess.Popen(
            [sys.executable, str(MOCK), "--socket", str(self.sock_path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(self.stop)
        self.wait_for_mock()

    def wait_for_mock(self):
        for _ in range(100):
            if self.sock_path.is_socket():
                try:
                    self.request("GET", ROUTE)
                    break
                except (ConnectionRefusedError, FileNotFoundError, OSError):
                    pass
            if self.process.poll() is not None:
                self.fail(f"mock exited: {self.process.stderr.read().decode()}")
            time.sleep(0.02)
        else:
            self.fail("mock failed to bind within 2 seconds")

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
        try:
            self.process.communicate(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.communicate()

    def request(self, method, route, body=b"", extra_headers=None):
        if isinstance(body, str):
            body = body.encode()
        headers = f"{method} {route} HTTP/1.0\r\nHost: localhost\r\n"
        if method == "POST":
            headers += f"Content-Length: {len(body)}\r\n"
            headers += "Content-Type: application/json\r\n"
        for key, value in (extra_headers or {}).items():
            headers += f"{key}: {value}\r\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(2)
            sock.connect(str(self.sock_path))
            sock.sendall((headers + "\r\n").encode() + body)
            data = bytearray()
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data.extend(chunk)
        header, separator, body = bytes(data).partition(b"\r\n\r\n")
        self.assertTrue(separator, "missing HTTP header terminator")
        status = int(header.split(b"\r\n", 1)[0].split()[1])
        headers = dict(line.split(b": ", 1) for line in header.split(b"\r\n")[1:] if b": " in line)
        self.assertEqual(int(headers[b"Content-Length"]), len(body))
        self.assertEqual(headers[b"Content-Type"], b"application/json; charset=utf-8")
        return status, json.loads(body)

    def test_network_status_contract(self):
        code, data = self.request("GET", "/fre3nder/api/v1/network/status")
        self.assertEqual(code, 200)
        self.assertEqual(data, {"api_version": 1, "ok": True, "operation": "network-status",
                                "network": {"lan": {"present": False, "connected": False},
                                            "wlan": {"present": True, "connected": True, "signal_dbm": -64}}})

    def test_timezone_catalog_selection_and_deferred_activation(self):
        route = "/fre3nder/api/v1/system/timezone"
        status, response = self.request("GET", route)
        self.assertEqual(status, 200)
        state = response["timezone"]
        self.assertEqual(state["configured"], "Etc/UTC")
        self.assertFalse(state["reboot_required"])
        self.assertIn("America/Indiana/Indianapolis", state["available"])
        status, response = self.request("POST", route, json.dumps({"timezone": "America/Indiana/Indianapolis"}))
        self.assertEqual(status, 200)
        self.assertEqual(response["timezone"], {"active": "Etc/UTC", "configured": "America/Indiana/Indianapolis", "reboot_required": True})
        status, response = self.request("GET", route)
        self.assertTrue(response["timezone"]["reboot_required"])
        self.assertEqual(response["timezone"]["configured"], "America/Indiana/Indianapolis")
        for payload in ({"timezone": "../etc/passwd"}, {"timezone": "Unknown/Place"}, {}, {"timezone": "Etc/UTC", "extra": 1}):
            self.assertEqual(self.request("POST", route, json.dumps(payload))[0], 400)
        status, response = self.request("POST", route, '{"timezone":"Etc/UTC"}')
        self.assertFalse(response["timezone"]["reboot_required"])

    def test_timezone_older_core_support_is_absent_without_affecting_system(self):
        self.stop()
        self.process = subprocess.Popen(
            [sys.executable, str(MOCK), "--socket", str(self.sock_path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            env={**os.environ, "FRE3NDERSCREEN_MOCK_TIMEZONE_UNSUPPORTED": "1"},
        )
        self.wait_for_mock()
        route = "/fre3nder/api/v1/system/timezone"
        self.assertEqual(self.request("GET", route)[0], 404)
        self.assertEqual(self.request("POST", route, '{"timezone":"Etc/UTC"}')[0], 404)
        self.assertEqual(self.request("GET", ROUTE)[0], 200)

    def test_backup_api_receipts_and_role_target_validation(self):
        prefix = "/fre3nder/api/v1/backup/"
        code, answer = self.request("GET", prefix + "status")
        self.assertEqual(code, 200)
        self.assertEqual(answer["operation"], "backup-status")
        self.assertIn("usb", answer["backup"]["backup_offer"]["home"]["targets"])
        for role, target in (("home", "usb"), ("sys", "usb"), ("sys", "home")):
            code, answer = self.request("POST", prefix + "create", json.dumps({"role": role, "target": target}))
            self.assertEqual(code, 202)
            self.assertEqual(answer["operation"], "backup-accepted")
            code, answer = self.request("GET", prefix + "status")
            receipt = answer["backup"]["execution"]
            self.assertEqual(receipt["state"], "succeeded")
            self.assertTrue(receipt["result"]["backup_result"][role]["verified"])
        self.assertEqual(self.request("POST", prefix + "create", '{"role":"home","target":"home"}')[0], 400)
        self.assertEqual(self.request("POST", prefix + "create", '{"role":"sys","target":"/tmp"}')[0], 400)

    def test_system_details_contract_and_synthetic_content(self):
        self.assertEqual(stat.S_IMODE(self.sock_path.stat().st_mode), 0o600)
        code, data = self.request("GET", ROUTE)
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["api_version"], 1)
        self.assertEqual(data["operation"], "system-details")
        info = data["system"]
        self.assertEqual(info["platform"]["architecture"], "mipsel")
        self.assertIn("simulator", info["platform"]["version"])
        self.assertEqual([item["role"] for item in info["storage"]], ["SYS", "HOME"])
        self.assertEqual(info["memory"]["used_bytes"] + info["memory"]["available_bytes"],
                         info["memory"]["total_bytes"])
        self.assertEqual(info["network"]["default_ipv4_route"]["interface"], "eth0")
        self.assertFalse(info["maintenance"]["enabled"])
        self.assertEqual(info["applications"]["display_frontend"]["name"], "fre3nderscreen")
        self.assertGreater(len(info["services"]), 3)

    def test_apps_status_details_and_simulated_removal(self):
        code, data = self.request("GET", "/fre3nder/api/v1/apps/status")
        self.assertEqual(code, 200)
        self.assertEqual(data["operation"], "apps-status")
        self.assertEqual(len(data["apps"]["installed"]), 4)
        self.assertEqual(data["apps"]["display"]["active"], "fre3nderscreen")
        repository = data["apps"]["repository"]
        self.assertEqual(repository["availability"], "checked")
        self.assertEqual(repository["check"], "ok")
        self.assertEqual(repository["updates"][0]["name"], "fluidd")
        self.assertEqual(repository["updates"][0]["offered"],
                         {"version": "1.38.0", "release_serial": 2, "channel": "stable"})
        self.assertEqual(self.request("GET", "/fre3nder/api/v1/apps/detail?name=fluidd")[0], 200)
        self.assertEqual(self.request("GET", "/fre3nder/api/v1/apps/detail?name=missing")[0], 404)
        code, data = self.request("POST", "/fre3nder/api/v1/apps/remove", '{"name":"demo-app"}')
        self.assertEqual(code, 202)
        self.assertEqual(data["operation"], "apps-accepted")
        apps = self.request("GET", "/fre3nder/api/v1/apps/status")[1]["apps"]
        self.assertNotIn("demo-app", [a["name"] for a in apps["installed"]])
        self.assertEqual(self.request("POST", "/fre3nder/api/v1/apps/remove",
                                      '{"name":"fre3nderscreen"}')[0], 409)
        self.assertEqual(self.request("POST", "/fre3nder/api/v1/ota/write")[0], 409)
        self.assertEqual(self.request("POST", "/fre3nder/api/v1/maintenance/enable")[0], 405)

    def test_simulated_usb_upload_then_install(self):
        route = "/fre3nder/api/v1/apps/upload"
        code, data = self.request("POST", route, b"dummy-archive", {
            "Content-Type": "application/octet-stream",
            "X-Fre3nder-Filename": "sample-app.fre3app",
        })
        self.assertEqual(code, 202)
        self.assertEqual(data["operation"], "apps-accepted")
        apps = self.request("GET", "/fre3nder/api/v1/apps/status")[1]["apps"]
        package_id = apps["packages"][0]["id"]
        self.assertIn(package_id, apps["verified_packages"])
        code, data = self.request("POST", "/fre3nder/api/v1/apps/install",
            json.dumps({"package_id": package_id, "storage": "home"}))
        self.assertEqual(code, 202)
        apps = self.request("GET", "/fre3nder/api/v1/apps/status")[1]["apps"]
        installed = next(a for a in apps["installed"] if a["name"] == "sample-app")
        self.assertEqual(installed["storage"], "home")
        self.assertEqual(apps["packages"], [])

    def test_repository_download_stages_without_installing_and_requires_separate_update(self):
        prefix = "/fre3nder/api/v1/apps/"
        initial = self.request("GET", prefix + "status")[1]["apps"]
        before = next(app for app in initial["installed"] if app["name"] == "fluidd")
        payload = json.dumps({"name": "fluidd", "release_serial": 2})
        code, answer = self.request("POST", prefix + "repository/download", payload)
        self.assertEqual(code, 202)
        self.assertEqual(answer["operation"], "apps-accepted")
        job = answer["execution"]
        self.assertEqual((job["operation"], job["state"]), ("repository-download", "running"))
        self.assertEqual(self.request("POST", prefix + "repository/download", payload)[0], 409)
        running = self.request("GET", prefix + "status")[1]["apps"]
        self.assertEqual(running["execution"]["state"], "running")
        self.assertEqual(running["packages"], [])
        ready = self.request("GET", prefix + "status")[1]["apps"]
        self.assertEqual(ready["execution"]["state"], "succeeded")
        self.assertEqual(ready["execution"]["id"], job["id"])
        ident = job["package_id"]
        self.assertIn(ident, ready["verified_packages"])
        self.assertEqual(ready["packages"], [{"id": ident, "size": 1024}])
        self.assertEqual(ready["execution"]["result"]["package"]["name"], "fluidd")
        for _ in range(2):
            repeated = self.request("GET", prefix + "status")[1]["apps"]
            self.assertEqual(repeated["execution"]["id"], job["id"])
            self.assertEqual(next(app for app in repeated["installed"] if app["name"] == "fluidd"), before)
            self.assertEqual(repeated["packages"], ready["packages"])
        code, _ = self.request("POST", prefix + "update", json.dumps({"name": "fluidd", "package_id": ident}))
        self.assertEqual(code, 202)
        updated = self.request("GET", prefix + "status")[1]["apps"]
        app = next(app for app in updated["installed"] if app["name"] == "fluidd")
        self.assertEqual((app["version"], app["release_serial"]), ("1.38.0", 2))
        self.assertEqual(app["storage"], before["storage"])
        self.assertEqual(updated["packages"], [])

    def test_repository_download_rejects_unoffered_release_and_extra_parameters(self):
        route = "/fre3nder/api/v1/apps/repository/download"
        for payload in ({"name": "fluidd", "release_serial": 99}, {"name": "missing", "release_serial": 2},
                        {"name": "fluidd", "release_serial": True},
                        {"name": "fluidd", "release_serial": 2, "url": "https://example.invalid/"}):
            self.assertEqual(self.request("POST", route, json.dumps(payload))[0], 409)
        self.assertEqual(self.request("GET", "/fre3nder/api/v1/apps/status")[1]["apps"]["packages"], [])

    def test_mutations_are_simulator_only_and_unknown_rejected(self):
        self.assertEqual(self.request("POST", "/fre3nder/api/v1/apps/arbitrary", "{}")[0], 404)
        self.assertEqual(self.request("POST", "/fre3nder/api/v1/apps/acknowledge", "{}")[0], 409)

    def test_termination_removes_socket(self):
        self.stop()
        self.assertFalse(self.sock_path.exists())


if __name__ == "__main__":
    unittest.main()
