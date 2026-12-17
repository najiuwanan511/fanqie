import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app import updater, update_install as install


class ExeUpdates(unittest.TestCase):
    def test_asset_identity(self):
        name = "FanqiePublisher-1.6.21-Windows-x64.exe"
        asset = dict(name=name, state="uploaded", size=5, digest="sha256:" + "a"*64,
                     browser_download_url=f"https://github.com/najiuwanan511/fanqie/releases/download/v1.6.21/{name}")
        release = dict(draft=False, prerelease=False, tag_name="v1.6.21", assets=[asset])
        self.assertEqual(updater.installable_release(release, "1.6.20").filename, name)
        self.assertIsNone(updater.installable_release(release, "1.6.21"))
        for key, val in (("digest", ""), ("size", 0), ("size", True), ("size", updater.ASSET_LIMIT+1),
                         ("name", name[:-3]+"msi"), ("browser_download_url", "https://example.com/"+name)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                updater.installable_release(dict(release, assets=[{**asset, key:val}]), "1.6.20")

    def handoff(self, code=0, mismatch=False, corrupt=False, identity=False):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d).resolve() / "安装 路径"
            job = folder / "updates" / "job-1"
            job.mkdir(parents=True)
            exe = folder / install.APP_EXE
            exe.touch()
            (job / "released").touch()
            package = job / "FanqiePublisher-1.6.22-Windows-x64.exe"
            package.write_bytes(b"setup")
            old = (exe, "1.6.21")
            digest = "0"*64 if corrupt else hashlib.sha256(b"setup").hexdigest()
            request = dict(pid=42, exe=str(exe), old_version=old[1], version="1.6.22", size=5, sha256=digest)
            (job / "request.json").write_text(json.dumps(request), encoding="utf8")
            kernel = MagicMock()
            kernel.WaitForSingleObject.return_value = 0
            with (patch.object(install, "VERSION", old[1]),
                  patch.object(install, "_open_parent", return_value=(kernel, 1)),
                  patch.object(install, "acquire_lock", return_value=MagicMock()),
                  patch.object(install, "registered_install", side_effect=[old, old, old if mismatch else (exe, "1.6.22")]),
                  patch.object(install, "_verify_setup_identity", side_effect=ValueError("identity") if identity else None),
                  patch.object(install, "_run_setup", return_value=code) as run,
                  patch.object(install.subprocess, "Popen") as start):
                rc = install.run_helper(job)
                if corrupt or identity:
                    run.assert_not_called()
                else:
                    run.assert_called_once_with(package, folder, job / "install.log")
                start.assert_called_once()
                self.assertEqual(start.call_args.args[0][0], str(exe))
                failed = bool(code or mismatch or corrupt or identity)
                self.assertEqual(rc, int(failed))
                self.assertEqual(json.loads((job / "result.json").read_text(encoding="utf8"))["state"],
                                 "failed" if failed else "ok")
                self.assertEqual(package.exists(), failed)

    def test_upgrade(self):
        self.handoff()
        args = install.setup_command("setup.exe", "D:/中文 路径", "install.log")
        for arg in ("/VERYSILENT", "/NORESTART", "/NOCLOSEAPPLICATIONS", "/DIR=D:/中文 路径"):
            self.assertIn(arg, args)

    def test_failed_setup_once(self):
        self.handoff(code=5)

    def test_registration_unchanged(self):
        self.handoff(mismatch=True)

    def test_wrong_digest(self):
        self.handoff(corrupt=True)

    def test_wrong_identity(self):
        self.handoff(identity=True)
