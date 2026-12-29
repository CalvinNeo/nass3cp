"""Client-side nathole tunnel settings: defaults, validation and peer expansion."""

import unittest
from unittest.mock import patch

from nass3cp import settings
from nass3cp.errors import ConfigError


class SettingsTests(unittest.TestCase):
    def test_defaults_include_the_send_side_transport_limits(self):
        values = settings.defaults()
        self.assertEqual((values["chunk"], values["window"], values["queue"]), (1200, 1024, 512))
        self.assertEqual(settings.describe()["numbers"]["chunk"], {"default": 1200, "min": 500})
        self.assertEqual(settings.describe()["numbers"]["window"], {"default": 1024, "min": 16})
        self.assertEqual(values["credit"], 0)
        self.assertEqual(settings.describe()["numbers"]["credit"], {"default": 0, "min": 0})

    def test_auto_credit_omits_worker_option_but_explicit_limits_survive(self):
        for credit in (0, 65536, 1048576, 16777216):
            with self.subTest(credit=credit), patch.object(settings, "load", return_value=settings.validate(
                    {"credit": credit})):
                peer = settings.apply_to_peer({"credit": 123456})
                if credit:
                    self.assertEqual(peer["credit"], credit)
                else:
                    self.assertNotIn("credit", peer)

    def test_transport_tuning_is_validated_and_applied_to_a_peer(self):
        values = settings.validate({"chunk": 1000, "window": 128, "queue": 256, "credit": 4194304})
        self.assertEqual((values["chunk"], values["window"], values["queue"], values["credit"]),
                         (1000, 128, 256, 4194304))
        for invalid in ({"chunk": 499}, {"window": 8}, {"queue": 63}, {"chunk": True},
                        {"window": 1.5}, {"credit": 65535}, {"credit": False}, {"credit": -1}):
            with self.subTest(body=invalid):
                with self.assertRaises(ConfigError):
                    settings.validate(invalid)
        peer = {}
        with patch.object(settings, "load", return_value=values):
            settings.apply_to_peer(peer)
        self.assertEqual((peer["chunk"], peer["window"], peer["queue"], peer["credit"]),
                         (1000, 128, 256, 4194304))
        self.assertEqual(peer["strategy"], "predict")

    def test_values_above_the_old_ceilings_are_kept_for_the_tunnel_to_clamp(self):
        values = settings.validate({"chunk": 9000, "window": 4096, "queue": 100000, "credit": 67108864,
                                    "rate_kib": 1048576, "fanout": 4096, "pps": 100000})
        self.assertEqual((values["chunk"], values["window"], values["queue"], values["credit"]),
                         (9000, 4096, 100000, 67108864))
        self.assertEqual((values["rate_kib"], values["fanout"], values["pps"]), (1048576, 4096, 100000))
        for invalid in ({"port_min": 65536}, {"port_max": 70000}):
            with self.subTest(body=invalid), self.assertRaises(ConfigError):
                settings.validate(invalid)

    def test_absent_transport_keys_keep_the_defaults(self):
        values = settings.validate({"strategy": "fanout"})
        self.assertEqual((values["chunk"], values["window"], values["queue"], values["credit"]),
                         (1200, 1024, 512, 0))
        self.assertEqual(values["strategy"], "fanout")
        self.assertEqual(settings.validate({"window": 256})["window"], 256)
