"""Client-side nathole tunnel settings: defaults, validation and peer expansion."""

import unittest
from unittest.mock import patch

from nass3cp import settings
from nass3cp.errors import ConfigError


class SettingsTests(unittest.TestCase):
    def test_defaults_include_the_send_side_transport_limits(self):
        values = settings.defaults()
        self.assertEqual((values["chunk"], values["window"], values["queue"]), (1200, 256, 512))
        self.assertEqual(settings.describe()["numbers"]["chunk"], {"default": 1200, "min": 500, "max": 1370})
        self.assertEqual(settings.describe()["numbers"]["window"], {"default": 256, "min": 16, "max": 1024})
        self.assertEqual(values["credit"], 1048576)
        self.assertEqual(settings.describe()["numbers"]["credit"],
                         {"default": 1048576, "min": 65536, "max": 16777216})

    def test_transport_tuning_is_validated_and_applied_to_a_peer(self):
        values = settings.validate({"chunk": 1000, "window": 128, "queue": 256, "credit": 4194304})
        self.assertEqual((values["chunk"], values["window"], values["queue"], values["credit"]),
                         (1000, 128, 256, 4194304))
        for invalid in ({"chunk": 1371}, {"chunk": 499}, {"window": 8}, {"window": 1025},
                        {"queue": 63}, {"chunk": True}, {"window": 1.5}, {"credit": 65535},
                        {"credit": 16777217}):
            with self.subTest(body=invalid):
                with self.assertRaises(ConfigError):
                    settings.validate(invalid)
        peer = {}
        with patch.object(settings, "load", return_value=values):
            settings.apply_to_peer(peer)
        self.assertEqual((peer["chunk"], peer["window"], peer["queue"], peer["credit"]),
                         (1000, 128, 256, 4194304))
        self.assertEqual(peer["strategy"], "predict")

    def test_absent_transport_keys_keep_the_defaults(self):
        values = settings.validate({"strategy": "fanout"})
        self.assertEqual((values["chunk"], values["window"], values["queue"], values["credit"]),
                         (1200, 256, 512, 1048576))
        self.assertEqual(values["strategy"], "fanout")
