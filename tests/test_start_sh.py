"""Launcher security and crash-propagation tests for relay/start.sh."""
import os
from pathlib import Path
import socket
import stat
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
START_SH = ROOT / "relay" / "start.sh"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _write_exec(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class StartShTests(unittest.TestCase):
    def _env(self, tmp: Path, **extra) -> dict:
        bin_dir = tmp / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        cfg_dir = tmp / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        for key in (
            "HERDR_RELAY_TOKEN",
            "HERDR_TUNNEL_MODE",
            "HERDR_RELAY_HOST",
            "HERDR_RELAY_PORT",
            "HERDR_TUNNEL_NAME",
        ):
            env.pop(key, None)
        env["HERDR_CONFIG_DIR"] = str(cfg_dir)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
        env.update(extra)
        return env

    def test_refuses_tokenless_temp_tunnel_and_non_loopback_bind(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            marker = tmp / "invoked"
            for tool in ("uv", "cloudflared"):
                _write_exec(tmp / "bin" / tool, f"#!/bin/sh\necho {tool} >> '{marker}'\nexit 0\n")

            res_tunnel = subprocess.run(
                ["bash", str(START_SH)],
                env=self._env(tmp, HERDR_TUNNEL_MODE="temp"),
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertNotEqual(res_tunnel.returncode, 0)
            self.assertIn("HERDR_RELAY_TOKEN is required", res_tunnel.stderr)
            self.assertFalse(marker.exists())

            res_lan = subprocess.run(
                ["bash", str(START_SH)],
                env=self._env(tmp, HERDR_RELAY_HOST="0.0.0.0"),
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertNotEqual(res_lan.returncode, 0)
            self.assertIn("HERDR_RELAY_TOKEN is required", res_lan.stderr)
            self.assertFalse(marker.exists())

    def test_sources_secrets_env_and_propagates_relay_crash_status(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            port = _free_port()
            env = self._env(tmp, HERDR_RELAY_PORT=str(port), HERDR_TUNNEL_MODE="temp")
            # Put token in secrets.env only — start.sh must load it so temp tunnel passes auth gate.
            (Path(env["HERDR_CONFIG_DIR"]) / "secrets.env").write_text(
                "HERDR_RELAY_TOKEN=from-secrets-file\n", encoding="utf-8"
            )
            _write_exec(
                tmp / "bin" / "cloudflared",
                "#!/bin/sh\necho 'https://unit-test.trycloudflare.com'\nsleep 30\n",
            )
            # Stub uv so the fake relay accepts one TCP probe, then crashes with exit code 17.
            _write_exec(
                tmp / "bin" / "uv",
                f"""#!/usr/bin/env python3
import socket, sys, time
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", {port}))
s.listen(4)
conn, _ = s.accept()
conn.close()
time.sleep(0.4)
s.close()
sys.exit(17)
""",
            )

            res = subprocess.run(
                ["bash", str(START_SH)],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(res.returncode, 17, res.stdout + res.stderr)
            self.assertIn("https://unit-test.trycloudflare.com", res.stdout)


if __name__ == "__main__":
    unittest.main()
