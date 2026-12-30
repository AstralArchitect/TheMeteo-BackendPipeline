#!/usr/bin/env python3
"""Tests unitaires pour l'isolation multi-utilisateurs et le durcissement sécurité."""

import importlib.util
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from buildconfig import installer  # noqa: E402
from buildconfig import security as sec  # noqa: E402


def _load_module(name: str, rel_path: str):
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


updater = _load_module("themeteo_updater", "daemon/themeteo_updater.py")
updater_apply = _load_module("themeteo_updater_apply", "daemon/themeteo_updater_apply.py")
themeteoctl = _load_module("themeteoctl", "daemon/themeteoctl.py")
cpu_freq = _load_module("cpu_freq_daemon", "extensions/frequencyconf/cpu_freq_daemon.py")
rtcwake = _load_module("rtcwake_daemon", "extensions/themeteo-rtcwake/rtcwake_daemon.py")
telemetry_dir = str(REPO_ROOT / "extensions" / "themeteo-telemetry")
if telemetry_dir not in sys.path:
    sys.path.insert(0, telemetry_dir)
telemetry = _load_module("telemetry_daemon", "extensions/themeteo-telemetry/telemetry_daemon.py")
cmd_exec = _load_module("command_executor", "extensions/themeteo-telemetry/command_executor.py")


class TestSecurityRenderers(unittest.TestCase):
    def test_validate_username(self):
        self.assertEqual(sec.validate_username("alice"), "alice")
        self.assertEqual(sec.validate_username("ops_user-1"), "ops_user-1")
        for bad in ("", "root;rm", "alice bob", "../etc", "UPPER"):
            with self.assertRaises(ValueError):
                sec.validate_username(bad)

    def test_core_service_preserves_podman_compat(self):
        unit = sec.render_core_service(dedicated_server=True, engine="podman", python_bin="/usr/bin/python3")
        self.assertIn("User=themeteo-core", unit)
        self.assertNotIn("User=root", unit)
        self.assertIn("ProtectSystem=strict", unit)
        self.assertIn("ProtectHome=yes", unit)
        self.assertIn("PrivateTmp=yes", unit)
        self.assertNotIn("NoNewPrivileges=yes", unit)
        self.assertNotIn("RestrictNamespaces=yes", unit)
        self.assertNotIn("PrivateDevices=yes", unit)
        self.assertNotIn("NoExecPaths=/", unit)

    def test_freq_service_hardened(self):
        unit = sec.render_freq_service(python_bin="/usr/bin/python3", enable_noexec=True, loginctl_bin="/usr/bin/loginctl")
        self.assertIn("User=themeteo-freq", unit)
        self.assertNotIn("User=root", unit)
        self.assertIn("NoNewPrivileges=yes", unit)
        self.assertIn("CapabilityBoundingSet=", unit)
        self.assertIn("AmbientCapabilities=", unit)
        self.assertIn("ProtectSystem=strict", unit)
        self.assertIn("ProtectHome=yes", unit)
        self.assertIn("PrivateTmp=yes", unit)
        self.assertIn("PrivateDevices=yes", unit)
        self.assertIn("PrivateNetwork=yes", unit)
        self.assertIn("ProtectKernelTunables=no", unit)
        self.assertIn("ReadOnlyPaths=/sys", unit)
        self.assertIn("NoExecPaths=/", unit)
        self.assertIn("ExecPaths=", unit)

    def test_rtcwake_service_hardened(self):
        unit = sec.render_rtcwake_service(
            python_bin="/usr/bin/python3",
            enable_noexec=True,
            loginctl_bin="/usr/bin/loginctl",
            systemctl_bin="/usr/bin/systemctl",
        )
        self.assertIn("User=themeteo-rtcwake", unit)
        self.assertNotIn("User=root", unit)
        self.assertIn("NoNewPrivileges=yes", unit)
        self.assertIn("CapabilityBoundingSet=", unit)
        self.assertIn("ProtectSystem=strict", unit)
        self.assertIn("ProtectHome=yes", unit)
        self.assertIn("PrivateTmp=yes", unit)
        self.assertIn("PrivateDevices=yes", unit)
        self.assertIn("PrivateNetwork=yes", unit)
        self.assertIn("ProtectKernelTunables=no", unit)
        self.assertIn("ReadOnlyPaths=/sys", unit)
        self.assertIn("/sys/class/rtc/rtc0/wakealarm", unit)
        self.assertIn("/sys/power/state", unit)
        self.assertIn("NoExecPaths=/", unit)
        self.assertIn("ExecPaths=", unit)

    def test_telemetry_service_hardened(self):
        unit = sec.render_telemetry_service(
            python_bin="/usr/bin/python3",
            enable_noexec=True,
            journalctl_bin="/usr/bin/journalctl",
            systemctl_bin="/usr/bin/systemctl",
            has_journal_group=True,
        )
        self.assertIn("User=themeteo-telemetry", unit)
        self.assertNotIn("User=root", unit)
        self.assertIn("NoNewPrivileges=yes", unit)
        self.assertIn("CapabilityBoundingSet=", unit)
        self.assertIn("ProtectSystem=strict", unit)
        self.assertIn("ProtectHome=yes", unit)
        self.assertIn("PrivateTmp=yes", unit)
        self.assertIn("PrivateDevices=yes", unit)
        self.assertIn("ProtectKernelTunables=yes", unit)
        self.assertIn("RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6", unit)
        self.assertIn("NoExecPaths=/", unit)
        self.assertIn("ExecPaths=", unit)
        self.assertIn("InaccessiblePaths=", unit)

    def test_updater_service_decoupled(self):
        unit = sec.render_updater_service(python_bin="/usr/bin/python3")
        self.assertIn("Type=oneshot", unit)
        self.assertIn("User=themeteo-updater", unit)
        self.assertIn("ExecStart=/usr/bin/python3 /usr/local/lib/themeteo/updater/themeteo_updater.py", unit)
        self.assertIn("ExecStartPost=+/usr/bin/python3 /usr/local/lib/themeteo/updater/themeteo_updater_apply.py", unit)

    def test_polkit_rules_strict(self):
        rules = sec.render_polkit_rules("alice")
        self.assertIn('"alice"', rules)
        self.assertIn("org.freedesktop.systemd1.manage-units", rules)
        self.assertNotIn("manage-unit-files", rules)
        self.assertIn("themeteo.service", rules)
        self.assertIn("themeteo-updater.service", rules)
        self.assertIn("themeteo-telemetry", rules)
        self.assertIn("themeteo-rtcwake", rules)

    def test_tmpfiles_conf_no_world_writable_or_tmp(self):
        conf = sec.render_tmpfiles_conf("alice")
        rules = "\n".join(ln for ln in conf.splitlines() if ln.strip() and not ln.strip().startswith("#"))
        self.assertNotIn("0666", rules)
        self.assertNotIn("0777", rules)
        self.assertNotIn("/tmp/", rules)
        self.assertIn("/run/themeteo/core", rules)
        self.assertIn("/run/themeteo/telemetry-ipc", rules)
        self.assertIn("/run/themeteo/updater", rules)

    def test_find_free_subid_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            subid = Path(tmp) / "subuid"
            subid.write_text("alice:100000:65536\nbob:165536:65536\n", encoding="utf-8")
            start, count = sec.find_free_subid_range(subid, size=65536, min_start=100000)
            self.assertEqual(count, 65536)
            self.assertGreaterEqual(start, 231072)


class TestFreqDaemonHardening(unittest.TestCase):
    def test_read_desktop_idle_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            idle_file = Path(tmp) / "idle.json"
            now = time.time()
            idle_file.write_text(json.dumps({"idle_seconds": 42.5, "ts": now}), encoding="utf-8")
            val = cpu_freq._read_desktop_idle_file(path=idle_file)
            self.assertAlmostEqual(val, 42.5, delta=1.0)
            # Stale file ignored
            idle_file.write_text(json.dumps({"idle_seconds": 10.0, "ts": now - 600}), encoding="utf-8")
            self.assertIsNone(cpu_freq._read_desktop_idle_file(path=idle_file))

    def test_has_writable_cpu_control(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_file = Path(tmp) / "scaling_max_freq"
            fake_file.write_text("1000000\n", encoding="utf-8")
            os.chmod(fake_file, 0o644)
            with mock.patch.object(cpu_freq.glob, "glob", return_value=[str(fake_file)]):
                self.assertTrue(cpu_freq.has_writable_cpu_control())
            with mock.patch.object(cpu_freq.glob, "glob", return_value=[]):
                self.assertFalse(cpu_freq.has_writable_cpu_control())

    def test_write_status_file_mode_0640(self):
        with tempfile.TemporaryDirectory() as tmp:
            status_path = Path(tmp) / "status.json"
            with mock.patch.object(cpu_freq, "STATUS_PATH", status_path), \
                 mock.patch.object(cpu_freq, "IS_ISOLATED", True):
                cpu_freq.write_status_file(
                    current_mode="AUTO",
                    current_val=35.0,
                    current_label="35W",
                    hw_max_khz=4000000,
                    user_idle_sec=120.0,
                    user_active=True,
                    override_info=None,
                    cpu_hw={"vendor": "test"},
                )
            mode = stat.S_IMODE(status_path.stat().st_mode)
            self.assertEqual(mode, 0o640)


class TestRtcwakeDaemonHardening(unittest.TestCase):
    def test_arm_rtc_wakealarm_and_suspend_sysfs(self):
        with tempfile.TemporaryDirectory() as tmp:
            wakealarm = Path(tmp) / "wakealarm"
            power_state = Path(tmp) / "state"
            wakealarm.write_text("", encoding="utf-8")
            power_state.write_text("freeze mem\n", encoding="utf-8")
            with mock.patch.object(rtcwake, "_rtc_uses_local_time", return_value=False):
                ok = rtcwake._arm_rtc_wakealarm_sysfs(1700000000, wakealarm_path=wakealarm)
                self.assertTrue(ok)
                self.assertEqual(wakealarm.read_text(encoding="utf-8").strip(), "1700000000")
            ok_s = rtcwake._suspend_via_sysfs("mem", power_state_path=power_state)
            self.assertTrue(ok_s)
            self.assertEqual(power_state.read_text(encoding="utf-8").strip(), "mem")

    def test_check_busy_locks_readonly(self):
        with tempfile.TemporaryDirectory() as tmp:
            l1 = Path(tmp) / "core.lock"
            ro_dir = Path(tmp) / "ro"
            ro_dir.mkdir()
            l2 = ro_dir / "updater.lock"
            l1.write_text(f"{os.getpid()}\n{int(time.time())}\nRUN\n", encoding="utf-8")
            l2.write_text(f"999999999\n{int(time.time()) - 99999}\nPULL\n", encoding="utf-8")
            os.chmod(ro_dir, 0o555)
            try:
                busy, pid, reason = rtcwake.check_busy_locks(lock_paths=[l2, l1])
                self.assertTrue(busy)
                self.assertEqual(pid, os.getpid())
                self.assertTrue(bool(reason))
                # l2 stale lock in read-only dir must NOT be deleted or raise PermissionError
                self.assertTrue(l2.exists())
            finally:
                os.chmod(ro_dir, 0o755)

    def test_scan_proc_for_pipeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_proc = Path(tmp) / "12345"
            fake_proc.mkdir()
            (fake_proc / "cmdline").write_bytes(b"python3\x00-m\x00src.pipeline_orchestrator\x00")
            self.assertTrue(rtcwake._scan_proc_for_pipeline(proc_root=Path(tmp)))
            (fake_proc / "cmdline").write_bytes(b"bash\x00-c\x00sleep 1\x00")
            self.assertFalse(rtcwake._scan_proc_for_pipeline(proc_root=Path(tmp)))

    def test_frequencyconf_boost_via_status_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            freq_status = Path(tmp) / "freq_status.json"
            freq_status.write_text(
                json.dumps({"sleep_inhibited": True, "override": {"active": True, "target_str": "MAX"}}),
                encoding="utf-8",
            )
            with mock.patch.object(rtcwake, "FREQ_STATUS_PATH", freq_status), \
                 mock.patch.object(rtcwake, "FREQ_OVERRIDE_PATH", Path(tmp) / "missing_override.json"):
                active, _ = rtcwake.is_frequencyconf_boost_active()
                self.assertTrue(active)
            freq_status.write_text(json.dumps({"sleep_inhibited": False}), encoding="utf-8")
            with mock.patch.object(rtcwake, "FREQ_STATUS_PATH", freq_status), \
                 mock.patch.object(rtcwake, "FREQ_OVERRIDE_PATH", Path(tmp) / "missing_override.json"):
                active2, _ = rtcwake.is_frequencyconf_boost_active()
                self.assertFalse(active2)

    def test_notify_telemetry_unix_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "events.sock"
            received = []
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(1)

            def _serve():
                conn, _ = srv.accept()
                data = conn.recv(4096)
                received.append(json.loads(data.decode("utf-8")))
                conn.sendall(b'{"ok": true}\n')
                conn.close()
                srv.close()

            th = threading.Thread(target=_serve, daemon=True)
            th.start()
            ok = rtcwake._notify_telemetry("SLEEP_ENTER", {"reason": "test"}, socket_path=sock_path)
            th.join(timeout=2)
            self.assertTrue(ok)
            self.assertEqual(len(received), 1)
            self.assertEqual(received[0]["cmd"], "push_event")
            self.assertEqual(received[0]["event_type"], "SLEEP_ENTER")


class TestTelemetryAndCommandExecutor(unittest.TestCase):
    def test_ipc_server_push_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "events.sock"
            stop_event = threading.Event()
            pushed = []

            def _fake_push(event_type, extra=None, timeout_sec=None, sample_sec=0.25):
                pushed.append((event_type, extra))
                return True, "ok", {}

            with mock.patch.object(telemetry, "push_event_detailed", side_effect=_fake_push):
                th = telemetry._start_ipc_server(sock_path, stop_event)
                self.assertIsNotNone(th)
                try:
                    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    c.connect(str(sock_path))
                    c.sendall(json.dumps({"cmd": "push_event", "event_type": "pre_sleep", "extra": {"a": 1}}).encode("utf-8") + b"\n")
                    resp = json.loads(c.recv(4096).decode("utf-8"))
                    c.close()
                    self.assertTrue(resp["ok"])
                    self.assertEqual(pushed, [("pre_sleep", {"a": 1})])

                    # Disallowed event type must be rejected
                    c_bad = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    c_bad.connect(str(sock_path))
                    c_bad.sendall(json.dumps({"cmd": "push_event", "event_type": "BAD_EVENT"}).encode("utf-8") + b"\n")
                    resp_bad = json.loads(c_bad.recv(4096).decode("utf-8"))
                    c_bad.close()
                    self.assertFalse(resp_bad["ok"])

                    c2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    c2.connect(str(sock_path))
                    c2.sendall(b'{"cmd": "status"}\n')
                    chunks = []
                    while True:
                        buf = c2.recv(8192)
                        if not buf:
                            break
                        chunks.append(buf)
                    resp2 = json.loads(b"".join(chunks).decode("utf-8"))
                    c2.close()
                    self.assertTrue(resp2["ok"])
                finally:
                    stop_event.set()
                    th.join(timeout=2)

    def test_collect_git_info_from_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            gi_path = Path(tmp) / "git_info.json"
            sample = {"available": True, "branch": "main", "head_short": "abc1234", "dirty": False}
            gi_path.write_text(json.dumps(sample), encoding="utf-8")
            info = cmd_exec.collect_git_info(Path(tmp), git_info_path=gi_path)
            self.assertTrue(info["available"])
            self.assertEqual(info["head_short"], "abc1234")
            self.assertEqual(info["branch"], "main")

    def test_execute_git_action_isolated_writes_request_and_reads_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            req_path = Path(tmp) / "update-request.json"
            res_path = Path(tmp) / "result.json"
            acks = []

            def _fake_ack(*args, **kwargs):
                acks.append((args, kwargs))
                return True, 200, {}

            def _fake_service_runner(cmd):
                self.assertTrue(req_path.is_file())
                req = json.loads(req_path.read_text(encoding="utf-8"))
                self.assertEqual(req["action"], "GIT_PULL")
                self.assertEqual(req["cmd_id"], "cmd-42")
                res_path.write_text(
                    json.dumps(
                        {
                            "cmd_id": "cmd-42",
                            "status": "SUCCEEDED",
                            "message": "ok",
                            "old_commit": "1111111",
                            "new_commit": "2222222",
                            "telemetry_updated": False,
                        }
                    ),
                    encoding="utf-8",
                )
                return 0, "", ""

            ok, restart_needed, msg = cmd_exec._execute_git_action_isolated(
                cmd={"cmd_id": "cmd-42", "action": "GIT_PULL"},
                cfg={"server_id": "srv-1", "api_url": "https://example.workers.dev", "ingest_api_token": "tok"},
                ack_fn=_fake_ack,
                service_runner=_fake_service_runner,
                request_path=req_path,
                result_path=res_path,
                poll_interval_sec=0.01,
                max_wait_sec=5.0,
            )
            self.assertTrue(ok, msg)
            self.assertFalse(restart_needed)
            self.assertTrue(len(acks) >= 1)


class TestDecoupledUpdater(unittest.TestCase):
    def test_validate_update_request(self):
        ok, _, _ = updater.validate_update_request({"cmd_id": "1", "action": "GIT_PULL"})
        self.assertTrue(ok)
        ok, _, _ = updater.validate_update_request({"cmd_id": "2", "action": "GIT_ROLLBACK", "target_ref": "abcdef1"})
        self.assertTrue(ok)
        ok, _, _ = updater.validate_update_request({"cmd_id": "3", "action": "RM_RF"})
        self.assertFalse(ok)
        ok, _, _ = updater.validate_update_request({"cmd_id": "4", "action": "GIT_ROLLBACK", "target_ref": "abc;id"})
        self.assertFalse(ok)

    def test_stage_update_rejects_unpinned_or_bad_signature(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / ".git").mkdir()
            cfg = {
                "repo_url": "",
                "branch": "main",
                "repo_dir": str(repo),
                "require_signed_commits": True,
                "allowed_signers_file": str(Path(tmp) / "allowed_signers"),
            }
            with mock.patch.object(updater, "DEFAULT_BUSY_LOCK_PATH", Path(tmp) / "busy.lock"), \
                 mock.patch.object(updater, "DEFAULT_STAGED_PATH", Path(tmp) / "staged.json"), \
                 mock.patch.object(updater, "DEFAULT_RESULT_PATH", Path(tmp) / "result.json"), \
                 mock.patch.object(updater, "DEFAULT_GIT_INFO_PATH", Path(tmp) / "git_info.json"):
                ok, res = updater.stage_update(cfg, {"cmd_id": "c1", "action": "GIT_PULL"})
                self.assertFalse(ok)
                self.assertEqual(res["status"], "FAILED")

    def test_verify_commit_signature_accept_and_reject(self):
        with tempfile.TemporaryDirectory() as tmp:
            signers = Path(tmp) / "allowed_signers"
            signers.write_text("alice@example.com ssh-ed25519 AAAA...\n", encoding="utf-8")
            ok_runner = lambda cmd, **kw: (0, 'Good "git" signature', "")
            bad_runner = lambda cmd, **kw: (1, "", "No signature")
            ok, _ = updater.verify_commit_signature(Path(tmp), "abc1234", signers, runner=ok_runner)
            self.assertTrue(ok)
            ok2, _ = updater.verify_commit_signature(Path(tmp), "abc1234", signers, runner=bad_runner)
            self.assertFalse(ok2)

    def test_apply_staged_update_rolls_back_on_build_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            staged = Path(tmp) / "staged.json"
            result = Path(tmp) / "result.json"
            lock = Path(tmp) / "busy.lock"
            git_info = Path(tmp) / "git_info.json"
            staged.write_text(
                json.dumps(
                    {
                        "cmd_id": "c99",
                        "action": "GIT_PULL",
                        "prev_head": "1111111111111111111111111111111111111111",
                        "prev_branch": "main",
                        "new_commit": "2222222222222222222222222222222222222222",
                        "telemetry_updated": False,
                    }
                ),
                encoding="utf-8",
            )
            cfg = {"repo_dir": str(repo), "require_signed_commits": False, "engine": "podman"}
            calls = []

            def _fake_runner(cmd, **kw):
                calls.append(cmd)
                if cmd[:2] == ["git", "rev-parse"] and "HEAD" in cmd:
                    return 0, "2222222222222222222222222222222222222222\n", ""
                return 0, "", ""

            with mock.patch.object(updater_apply, "_rebuild_images_as_core", return_value=(False, "build boom")), \
                 mock.patch.object(updater_apply, "deploy_readonly_tree") as mock_deploy:
                ok, res = updater_apply.apply_staged_update(
                    cfg=cfg,
                    staged_path=staged,
                    result_path=result,
                    busy_lock_path=lock,
                    git_info_path=git_info,
                    runner=_fake_runner,
                )
                self.assertFalse(ok)
                self.assertEqual(res["status"], "FAILED")
                mock_deploy.assert_not_called()
                self.assertTrue(any("reset" in c and "--hard" in c for c in calls))


class TestInstallerAndCliIsolated(unittest.TestCase):
    def test_rewrite_telemetry_conf_for_isolated(self):
        raw = (
            "worker_url = https://example.workers.dev\n"
            "data_dir = /home/matth/Documents/TheMeteo/TheMeteoBackend/data\n"
            "rtcwake_status_path = /home/matth/Documents/TheMeteo/extensions/themeteo-rtcwake/status.json\n"
            "freq_status_path = /home/matth/Documents/TheMeteo/extensions/frequencyconf/status.json\n"
            "busy_lock_path = /tmp/themeteo_busy.lock\n"
        )
        out = installer._rewrite_telemetry_conf_for_isolated(raw)
        self.assertIn("worker_url = https://example.workers.dev", out)
        self.assertIn(str(sec.VAR_CORE_STATE_DIR), out)
        self.assertIn(str(sec.RTCWAKE_STATUS_PATH), out)
        self.assertIn(str(sec.FREQ_STATUS_PATH), out)
        self.assertIn(str(sec.TELEMETRY_BUSY_LOCK_PATH), out)
        self.assertNotIn("/tmp/themeteo_busy.lock", out)

    def test_render_install_readme_mentions_isolation(self):
        text = installer._render_install_readme(
            install_dir=Path("/usr/local/lib/themeteo"),
            mode="fixed",
            execution_mode="systemd",
            engine="podman",
            upload_provider="cloudflare",
            dedicated_server=True,
            extensions=["frequencyconf", "themeteo-telemetry"],
            system_isolated=True,
            installer_user="alice",
            require_signed_commits=True,
        )
        self.assertIn("themeteo-core", text)
        self.assertIn("themeteo-updater", text)
        self.assertIn("alice", text)
        self.assertIn("Polkit", text)

    def test_check_prerequisites_accepts_system_isolated(self):
        res = installer.check_prerequisites(
            repo_root=REPO_ROOT,
            mode="fixed",
            execution_mode="systemd",
            extensions=["frequencyconf"],
            system_isolated=True,
        )
        self.assertIsInstance(res, dict)
        self.assertIn("ok", res)
        self.assertIn("missing", res)

    def test_themeteoctl_isolated_paths_and_parser(self):
        cfg = {"system_isolated": True, "paths": {}}
        paths = themeteoctl._resolve_runtime_paths(cfg, Path("/etc/themeteo"))
        self.assertEqual(paths["busy_lock_path"], themeteoctl.ISO_CORE_BUSY_LOCK_PATH)
        self.assertEqual(paths["env_file"], themeteoctl.ISO_CORE_ENV_PATH)
        self.assertEqual(paths["daemon"], themeteoctl.ISO_LIB_DIR / "core" / "themeteo_daemon.py")

        parser = themeteoctl.build_arg_parser()
        args = parser.parse_args(["logs", "--source", "updater"])
        self.assertEqual(args.source, "updater")


if __name__ == "__main__":
    unittest.main()
