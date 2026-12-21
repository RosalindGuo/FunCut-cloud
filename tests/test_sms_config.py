"""Offline SMS settings loading; no real secrets or network requests."""
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch
from uuid import uuid4

from app import config


class SMSConfigTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(__file__).resolve().parents[1] / ".test-tmp" / "sms-config"
        self.root = self.base / uuid4().hex
        self.root.mkdir(parents=True)
        self.addCleanup(self.cleanup)
        self.stack.enter_context(patch.object(config, "ROOT", self.root))
        self.stack.enter_context(patch.dict(os.environ, {}, clear=True))

    def cleanup(self):
        if self.root.resolve().parent != self.base.resolve():
            raise AssertionError("Refusing cleanup outside isolated SMS settings")
        shutil.rmtree(self.root)

    def test_unconfigured_defaults_do_not_enable_real_delivery(self):
        loaded = config._load().sms
        self.assertFalse(loaded.enabled)
        self.assertEqual(loaded.sign_key_file, "")
        self.assertEqual(loaded.timeout, 10)

    def test_toml_loads_private_file_reference_without_exposing_it_in_repr(self):
        (self.root / "config.toml").write_text(
            '[sms]\nenabled=true\nbase_url="https://sms.example.test/"\n'
            'sign_key_file="private-fixture/key.txt"\ntimeout=7\n', encoding="utf-8")
        loaded = config._load().sms
        self.assertTrue(loaded.enabled)
        self.assertEqual(loaded.base_url, "https://sms.example.test")
        self.assertEqual(loaded.timeout, 7)
        self.assertEqual(loaded.sign_key_file, "private-fixture/key.txt")
        self.assertNotIn("private-fixture", repr(loaded))

    def test_environment_can_disable_and_override_the_file_reference(self):
        (self.root / "config.toml").write_text(
            '[sms]\nenabled=true\nbase_url="https://toml.example.test"\n'
            'sign_key_file="toml-key.txt"\n', encoding="utf-8")
        with patch.dict(os.environ, {"SMS_ENABLED": "false", "SMS_BASE_URL": "https://env.example.test/",
                                     "SMS_SIGN_KEY_FILE": "env-key.txt", "SMS_TIMEOUT": "9"}):
            loaded = config._load().sms
        self.assertFalse(loaded.enabled)
        self.assertEqual(loaded.base_url, "https://env.example.test")
        self.assertEqual(loaded.sign_key_file, "env-key.txt")
        self.assertEqual(loaded.timeout, 9)


if __name__ == "__main__":
    unittest.main()
