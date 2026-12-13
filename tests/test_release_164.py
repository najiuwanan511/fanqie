from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app import update_install as install
from app.maintenance import MaintenanceGate


class TestMaintenanceGate(unittest.TestCase):
    def test_never_reserve_during_task_or_mutating_request(self):
        gate = MaintenanceGate()
        self.assertFalse(gate.reserve(lambda: True))
        with gate.mutation() as allowed:
            self.assertTrue(allowed)
            self.assertFalse(gate.reserve(lambda: False))
        self.assertTrue(gate.reserve(lambda: False))
        with gate.mutation() as allowed:
            self.assertFalse(allowed)
        gate.release()
        with gate.mutation() as allowed:
            self.assertTrue(allowed)


class TestInstallerHandoff(unittest.TestCase):
    @contextmanager
    def fixture(self, *, status=0, released=True, exit_code=0, correct_product=True, correct_digest=True):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            exe = root / "Original Install Folder" / install.APP_EXE
            exe.parent.mkdir()
            exe.touch()
            job = root / "updates" / "job-fixture"
            job.mkdir(parents=True)
            msi = job / "FanqiePublisher-1.6.5-Windows-x64.msi"
            msi.write_bytes(b"local fixture")
            change = hashlib.sha256(msi.read_bytes() if correct_digest else b"not this file").hexdigest()
            (job / "request.json").write_text(json.dumps(
                {"exe": str(exe), "pid": 4321, "old_version": "1.6.4", "version": "1.6.5",
                 "sha256": change, "size": msi.stat().st_size}), encoding="utf-8")
            if released:
                (job / "released").touch()
            kernel = Mock()
            kernel.WaitForSingleObject.return_value = status
            with (patch.object(install, "VERSION", "1.6.4"),
                  patch.object(install, "acquire_lock") as lock,
                  patch.object(install, "_open_parent", return_value=(kernel, 42)),
                  patch.object(install, "registered_install", side_effect=[(exe,"1.6.4"),(exe,"1.6.4"),(exe,"1.6.5")]),
                  patch.object(install, "_msi_properties", return_value={"UpgradeCode":install.UPGRADE_CODE if correct_product else "{other}",
                                                                        "ProductVersion":"1.6.5"}),
                  patch.object(install, "_run_installer", return_value=exit_code) as run,
                  patch.object(install.subprocess, "Popen") as restart,
                  patch.object(install, "_notify") as notify):
                yield job, exe, msi, run, restart, notify, lock

    def test_success_retains_original_path_and_restarts(self):
        with self.fixture() as (job, exe, msi, run, restart, _, lock):
            self.assertEqual(install.run_helper(job), 0)
            run.assert_called_once_with(msi, exe.parent, job / "install.log")
            restart.assert_called_once()
            self.assertEqual(restart.call_args.args[0], [str(exe), "--update-result", str(job / "result.json")])
            self.assertEqual(json.loads((job / "result.json").read_text(encoding="utf-8"))["state"], "ok")
            lock.return_value.close.assert_called_once()
            self.assertFalse(msi.exists())

    def test_no_install_without_approval_or_old_process_exit(self):
        for case in ({"released":False}, {"status":258}):
            with self.subTest(case=case), self.fixture(**case) as (job, _, msi, run, restart, _, _):
                self.assertEqual(install.run_helper(job), 2)
                run.assert_not_called()
                restart.assert_not_called()
                self.assertTrue(msi.exists())

    def test_reject_wrong_product_or_changed_msi_before_running(self):
        for case in ({"correct_product":False}, {"correct_digest":False}):
            with self.subTest(case=case), self.fixture(**case) as (job, _, msi, run, restart, _, _):
                self.assertEqual(install.run_helper(job), 1)
                run.assert_not_called()
                restart.assert_called_once()
                self.assertTrue(msi.exists())

    def test_install_failure_or_reboot_is_not_success(self):
        with self.fixture(exit_code=1603) as (job, _, msi, run, restart, _, _):
            self.assertEqual(install.run_helper(job), 1)
            self.assertEqual(json.loads((job / "result.json").read_text(encoding="utf-8"))["state"], "failed")
            restart.assert_called_once()
            self.assertTrue(msi.exists())
        with self.fixture(exit_code=3010) as (job, _, msi, run, restart, notify, _):
            self.assertEqual(install.run_helper(job), 0)
            self.assertEqual(json.loads((job / "result.json").read_text(encoding="utf-8"))["state"], "reboot")
            restart.assert_not_called()
            self.assertTrue(msi.exists())
            self.assertIn("重启 Windows", notify.call_args.args[0])

    def test_installer_command_is_quiet_and_never_forces_a_reboot(self):
        args = install.installer_command(Path("msiexec.exe"), Path("update.msi"), Path(r"D:\Folder With Spaces"), Path("install.log"))
        self.assertIn("/qn", args)
        self.assertIn("/norestart", args)
        self.assertIn(r' INSTALLFOLDER="D:\Folder With Spaces"', args)
