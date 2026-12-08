"""Unit and integration tests for the herdr-core (`hc` + `herdr-app`) relay backend."""
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "relay"))
sys.path.insert(0, str(ROOT / "tests"))

import hc_backend  # noqa: E402
from test_herdr_relay import loaded_relay  # noqa: E402


def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class HcBackendProjectionTests(unittest.TestCase):
    def test_address_encoding_roundtrips_federated_machines(self):
        self.assertEqual(hc_backend.encode_pane_id("t7"), "t7")
        self.assertEqual(hc_backend.decode_pane_id("t7"), "t7")
        self.assertFalse(hc_backend.is_federated_pane_id("t7"))

        self.assertEqual(hc_backend.encode_pane_id("rohan/t7"), "rohan:t7")
        self.assertEqual(hc_backend.decode_pane_id("rohan:t7"), "rohan/t7")
        self.assertTrue(hc_backend.is_federated_pane_id("rohan:t7"))

    def test_projects_herdr_app_spaces_and_headless_terminals_plus_shells(self):
        terminals = [
            {
                "address": "t1",
                "argv": ["/bin/bash"],
                "cwd": "/root",
                "foreground": {"argv": ["omp"], "cwd": "/work/biot", "name": "omp", "pid": 100},
                "labels": {
                    "herdr.space": "sp_biot",
                    "herdr.tab": "tb_biot_1",
                    "where": "biot / 1",
                },
                "name": None,
                "reported": True,
                "rows": 42,
                "state": "live",
                "status": {"app": "omp", "state": "working", "title": "Running test suite"},
                "title": "user@box: ~/biot",
            },
            {
                "address": "vps/t7",
                "argv": ["claude"],
                "cwd": "/srv/api",
                "foreground": {"argv": ["claude"], "cwd": "/srv/api", "name": "claude", "pid": 200},
                "labels": {},
                "name": "deploy-check",
                "reported": False,
                "rows": 36,
                "state": "live",
                "status": {"app": "claude", "state": "blocked", "kind": "permission", "msg": "Allow Bash(git status)?"},
                "title": "Claude Code",
            },
            {
                "address": "t3",
                "argv": ["/bin/bash"],
                "cwd": "/work/biot",
                "foreground": {"argv": ["/bin/bash"], "cwd": "/work/biot", "name": "bash", "pid": 300},
                "labels": {
                    "herdr.space": "sp_biot",
                    "herdr.tab": "tb_biot_2",
                    "where": "biot / 2",
                },
                "name": None,
                "reported": False,
                "rows": 40,
                "state": "live",
                "status": None,
                "title": "root@box: ~/biot",
            },
            {
                "address": "t9",
                "argv": ["claude"],
                "cwd": "/work/done",
                "state": "finished",
                "status": None,
            },
        ]

        projected = hc_backend.project_terminals(terminals, focused_terminal="t1")
        panes = projected["panes"]
        self.assertEqual([p["pane_id"] for p in panes], ["t1", "vps:t7", "t3"])

        p1, p2, p3 = panes
        self.assertEqual(p1["agent"], "omp")
        self.assertEqual(p1["agent_status"], "working")
        self.assertEqual(p1["cwd"], "/work/biot")
        self.assertEqual(p1["workspace_id"], "sp_biot")
        self.assertEqual(p1["tab_id"], "tb_biot_1")
        self.assertEqual(p1["terminal_title_stripped"], "Running test suite")
        self.assertTrue(p1["focused"])

        self.assertEqual(p2["pane_id"], "vps:t7")
        self.assertEqual(p2["agent"], "claude")
        self.assertEqual(p2["agent_status"], "blocked")
        self.assertEqual(p2["label"], "deploy-check")
        self.assertEqual(p2["workspace_id"], "hc-space:vps-api")

        self.assertNotIn("agent", p3)
        self.assertEqual(p3["terminal_title_stripped"], "")

        workspaces = {w["workspace_id"]: w for w in projected["workspaces"]}
        self.assertEqual(workspaces["sp_biot"]["label"], "biot")
        self.assertEqual(workspaces["sp_biot"]["pane_count"], 2)
        self.assertEqual(workspaces["sp_biot"]["tab_count"], 2)
        self.assertTrue(workspaces["sp_biot"]["focused"])

    def test_key_and_text_translations_preserve_no_trailing_enter_contract(self):
        self.assertEqual(hc_backend.herdr_key_to_hc("C-c"), "ctrl+c")
        self.assertEqual(hc_backend.herdr_key_to_hc("BTab"), "shift+tab")
        self.assertEqual(hc_backend.herdr_key_to_hc("BSpace"), "backspace")
        self.assertEqual(hc_backend.herdr_key_to_hc("Escape"), "esc")
        self.assertEqual(hc_backend.herdr_key_to_hc("Enter"), "enter")
        self.assertEqual(hc_backend.herdr_key_to_hc("ctrl+Home"), "ctrl+home")

        keys = hc_backend.text_to_hc_keys("git status\t-s")
        self.assertEqual(
            keys,
            ["g", "i", "t", "space", "s", "t", "a", "t", "u", "s", "tab", "-", "s"],
        )
        self.assertNotIn("enter", keys)


class HcBackendRelayIntegrationTests(unittest.TestCase):
    def _make_fake_hc(self, tmp: Path) -> tuple[Path, Path, Path]:
        log_path = tmp / "hc_calls.jsonl"
        hc_script = _write_exec(
            tmp / "bin" / "hc",
            f"""#!/usr/bin/env python3
import json, sys

LOG = {str(log_path)!r}
argv = sys.argv[1:]

if argv[:2] == ["put", "--json"]:
    terminal, staged = argv[2], argv[3]
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"cli": "put", "terminal": terminal, "file": staged}}) + "\\n")
    print(json.dumps({{"path": f"/remote-drops/{{terminal.replace('/', '_')}}/" + staged.rsplit("/", 1)[-1], "bytes": 4}}))
    sys.exit(0)

if argv == ["connect"]:
    for raw in sys.stdin:
        msg = json.loads(raw)
        method = msg["method"]
        params = msg.get("params") or {{}}
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({{"method": method, "params": params}}) + "\\n")
        if method == "terminal.list":
            res = {{
                "hidden_finished": 0,
                "terminals": [
                    {{
                        "address": "t1",
                        "argv": ["claude"],
                        "cwd": "/work/app",
                        "foreground": {{"argv": ["claude", "--resume"], "cwd": "/work/app", "name": "claude", "pid": 42}},
                        "labels": {{"herdr.space": "sp1", "herdr.tab": "tb1", "where": "app / main"}},
                        "name": None,
                        "reported": True,
                        "rows": 40,
                        "state": "live",
                        "status": {{"app": "claude", "state": "blocked", "kind": "permission"}},
                        "title": "Claude Code",
                    }},
                    {{
                        "address": "vps/t7",
                        "argv": ["codex"],
                        "cwd": "/srv/worker",
                        "foreground": {{"argv": ["codex"], "cwd": "/srv/worker", "name": "codex", "pid": 99}},
                        "labels": {{}},
                        "name": "worker",
                        "reported": True,
                        "rows": 30,
                        "state": "live",
                        "status": {{"app": "codex", "state": "idle"}},
                        "title": "",
                    }},
                    {{
                        "address": "t2",
                        "argv": ["/bin/zsh"],
                        "cwd": "/work/app",
                        "foreground": {{"argv": ["/bin/zsh"], "cwd": "/work/app", "name": "zsh", "pid": 43}},
                        "labels": {{"herdr.space": "sp1", "herdr.tab": "tb1", "where": "app / main"}},
                        "name": None,
                        "reported": False,
                        "rows": 40,
                        "state": "live",
                        "status": None,
                        "title": "dev@mac: ~/app",
                    }},
                ],
            }}
        elif method == "terminal.read":
            lines = params.get("lines", 0)
            res = {{"complete": True, "how": "screen" if lines == 0 else "history", "text": f"lines={{lines}}\\n1. Yes\\n2. No"}}
        elif method == "terminal.get":
            res = {{"address": params["terminal"], "foreground": {{"name": "zsh", "argv": ["/bin/zsh", "-l"], "cwd": "/work/app", "pid": 43}}}}
        elif method == "server.status":
            res = {{"core": {{"id": "c1", "name": "workstation"}}}}
        else:
            res = {{"ok": True}}
        print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": res}}))
    sys.exit(0)

sys.exit(1)
""",
        )
        app_script = _write_exec(
            tmp / "bin" / "herdr-app",
            f"""#!/usr/bin/env python3
import json, sys
with open({str(log_path)!r}, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"herdr_app": sys.argv[1:]}}) + "\\n")
sys.exit(0)
""",
        )
        return hc_script, app_script, log_path

    def test_explicit_hc_backend_drives_listing_spaces_reads_inputs_focus_and_federated_uploads(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            hc_script, app_script, log_path = self._make_fake_hc(tmp)
            hc_backend.clear_cache()

            with mock.patch.dict(
                os.environ,
                {
                    "HERDR_BACKEND": "hc",
                    "HC_BIN": str(hc_script),
                    "HERDR_APP_BIN": str(app_script),
                },
                clear=False,
            ):
                with loaded_relay(shell_panes="1") as relay:
                    agents, shells = relay.list_panes_from_host()
                    self.assertEqual([a["pane_id"] for a in agents], ["t1", "vps:t7"])
                    self.assertEqual([s["pane_id"] for s in shells], ["t2"])
                    self.assertEqual(agents[0]["workspace_label"], "app")
                    self.assertEqual(agents[0]["status"], "blocked")

                    workspaces, tabs = relay.get_spaces_from_host()
                    self.assertEqual(workspaces[0]["workspace_id"], "sp1")
                    self.assertEqual(workspaces[0]["label"], "app")
                    self.assertTrue(any(t["tab_id"] == "tb1" for t in tabs))

                    visible = relay.read_pane("t1")
                    self.assertIn("lines=0", visible)
                    recent = relay.run_herdr("pane", "read", "t1", "--lines", "80", "--source", "recent")
                    self.assertIn("lines=80", recent)

                    proc_info = relay.pane_process("t2")
                    self.assertEqual(proc_info["name"], "zsh")

                    self.assertTrue(relay._mutate_herdr("pane", "send-keys", "vps:t7", "C-c", "Enter"))
                    self.assertTrue(relay._mutate_herdr("pane", "send-text", "t1", "hi there"))
                    relay.run_herdr("agent", "prompt", "vps:t7", "ship it")
                    self.assertTrue(relay._mutate_herdr("agent", "rename", "t1", "reviewer"))
                    self.assertTrue(relay._mutate_herdr("agent", "focus", "vps:t7"))

                    relay.update_pane_maps(agents, shells)
                    spool = tmp / "upload.png"
                    spool.write_bytes(b"data")
                    dest = relay.store_upload(str(spool), "vps:t7", "shot.png")
                    self.assertTrue(dest.startswith("/remote-drops/vps_t7/"))
                    self.assertFalse(spool.exists())

            calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
            methods = [c.get("method") for c in calls if "method" in c]
            self.assertIn("terminal.keys", methods)
            self.assertIn("terminal.send", methods)
            self.assertIn("terminal.label", methods)

            key_calls = [c["params"] for c in calls if c.get("method") == "terminal.keys"]
            self.assertIn({"terminal": "vps/t7", "keys": ["ctrl+c", "enter"]}, key_calls)
            self.assertIn(
                {"terminal": "t1", "keys": ["h", "i", "space", "t", "h", "e", "r", "e"]},
                key_calls,
            )
            send_calls = [c["params"] for c in calls if c.get("method") == "terminal.send"]
            self.assertEqual(send_calls, [{"terminal": "vps/t7", "text": "ship it", "force": True}])
            app_calls = [c["herdr_app"] for c in calls if "herdr_app" in c]
            self.assertEqual(app_calls, [["do", "agent.focus", "--terminal", "vps/t7"]])

    def test_auto_mode_falls_back_to_hc_when_classic_herdr_is_unavailable(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            hc_script, app_script, _log_path = self._make_fake_hc(tmp)
            broken_herdr = _write_exec(
                tmp / "bin" / "herdr",
                "#!/bin/sh\necho '{\"error\":{\"message\":\"server not running\"}}'\nexit 1\n",
            )
            hc_backend.clear_cache()

            with mock.patch.dict(
                os.environ,
                {
                    "HERDR_BACKEND": "auto",
                    "HC_BIN": str(hc_script),
                    "HERDR_APP_BIN": str(app_script),
                },
                clear=False,
            ):
                with loaded_relay(herdr_bin=str(broken_herdr)) as relay:
                    agents, _shells = relay.list_panes_from_host()
                    self.assertEqual([a["pane_id"] for a in agents], ["t1", "vps:t7"])
                    self.assertEqual(relay._host_backend.get("local"), "hc")


@unittest.skipUnless(shutil.which("hc"), "hc is not installed on this machine")
class LiveHcSmokeTests(unittest.TestCase):
    def test_live_hc_connect_server_status_and_terminal_list_parse_cleanly(self):
        hc_bin = shutil.which("hc")
        ok, status, err = hc_backend.hc_rpc("server.status", {}, hc_bin=hc_bin)
        if not ok:
            self.skipTest(f"hc daemon not running: {err}")
        self.assertIsInstance(status, dict)
        res = hc_backend.invoke_as_herdr("pane", "list", hc_bin=hc_bin)
        self.assertEqual(res.returncode, 0)
        panes = json.loads(res.stdout)["result"]["panes"]
        self.assertIsInstance(panes, list)


if __name__ == "__main__":
    unittest.main()
