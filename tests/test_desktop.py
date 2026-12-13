import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import storage
from app.automator import automator


class TestDesktopRuntime(unittest.TestCase):
    def test_site_automation_uses_only_firefox(self):
        playwright = Mock()
        with patch.object(storage, "ensure_dirs"), patch("app.automator._restore_saved_cookies_if_needed", return_value=False):
            context = automator._launch_persistent_context(playwright, headless=True)
        playwright.firefox.launch_persistent_context.assert_called_once_with(
            user_data_dir=str(storage.BROWSER_PROFILE_DIR), headless=True, no_viewport=True, locale="zh-CN"
        )
        self.assertIs(context, playwright.firefox.launch_persistent_context.return_value)
        self.assertFalse(playwright.chromium.mock_calls)

    def test_installed_user_data_path_is_separate_from_installation(self):
        with patch.object(storage.sys, "frozen", True, create=True), patch.dict(storage.os.environ, {"LOCALAPPDATA": r"C:\UserData\Local"}):
            self.assertEqual(storage.get_app_dir(), Path(r"C:\UserData\Local") / "FanqiePublisher")
