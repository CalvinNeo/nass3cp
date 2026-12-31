"""Client-side nathole tunnel settings: defaults, validation and peer expansion."""

import unittest
from unittest.mock import patch

from nass3cp import settings
from nass3cp.errors import ConfigError


class SettingsTests(unittest.TestCase):
    def test_defaults_include_the_send_side_transport_limits(self):
        values = settings.defaults()
        self.assertEqual((values["chunk"], values["window"], values["queue"]), (1200, 1024, 512))
        self.assertEqual(settings.describe()["numbers"]["chunk"], {"default": 1200})
        self.assertEqual(settings.describe()["numbers"]["window"], {"default": 1024})
        self.assertEqual(values["credit"], 0)
        self.assertEqual(settings.describe()["numbers"]["credit"], {"default": 0})

    def test_auto_credit_omits_worker_option_but_explicit_limits_survive(self):
        for credit in (0, 1, 65535, 65536, 1048576, 16777216):
            with self.subTest(credit=credit), patch.object(settings, "load", return_value=settings.validate(
                    {"credit": credit})):
                peer = settings.apply_to_peer({"credit": 123456})
                if credit:
                    self.assertEqual(peer["credit"], credit)
                else:
                    self.assertNotIn("credit", peer)

    def test_payload_budget_defaults_for_old_settings_and_reaches_the_worker(self):
        self.assertEqual(settings.validate({"queue": 64})["buffer_budget_mib"], 128)
        self.assertEqual(settings.describe()["numbers"]["buffer_budget_mib"], {"default": 128})
        for budget in (1, 64, 256, 4096):
            values = settings.validate({"buffer_budget_mib": budget})
            with self.subTest(budget=budget), patch.object(settings, "load", return_value=values):
                self.assertEqual(settings.apply_to_peer({})["buffer_budget_mib"], budget)
        for invalid in (0, -1, True, 1.5, "64", None):
            with self.subTest(invalid=invalid), self.assertRaises(ConfigError):
                settings.validate({"buffer_budget_mib": invalid})

    def test_transport_tuning_is_validated_and_applied_to_a_peer(self):
        values = settings.validate({"chunk": 1000, "window": 128, "queue": 256, "credit": 4194304})
        self.assertEqual((values["chunk"], values["window"], values["queue"], values["credit"]),
                         (1000, 128, 256, 4194304))
        for invalid in ({"chunk": 0}, {"window": 0}, {"queue": 0}, {"chunk": True}, {"pps": 0},
                        {"window": 1.5}, {"rate_kib": -1}, {"credit": False}, {"credit": -1}):
            with self.subTest(body=invalid):
                with self.assertRaises(ConfigError):
                    settings.validate(invalid)
        peer = {}
        with patch.object(settings, "load", return_value=values):
            settings.apply_to_peer(peer)
        self.assertEqual((peer["chunk"], peer["window"], peer["queue"], peer["credit"]),
                         (1000, 128, 256, 4194304))
        self.assertEqual(peer["strategy"], "predict")

    def test_positive_preferences_below_old_minimums_reach_the_worker(self):
        values = {"chunk": 1, "window": 1, "queue": 1, "credit": 1, "port_min": 1, "port_max": 4}
        with patch.object(settings, "load", return_value=settings.validate(values)):
            peer = settings.apply_to_peer({})
        self.assertEqual({key: peer[key] for key in values}, values)
        with self.assertRaises(ConfigError):
            settings.validate({"port_min": 1, "port_max": 3})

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
