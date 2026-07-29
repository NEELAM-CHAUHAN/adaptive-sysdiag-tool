"""
Unit tests for sysdiag.py

Run with:
    python -m unittest test_sysdiag.py -v
or simply:
    python test_sysdiag.py
"""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

import sysdiag


class TestMachineClassification(unittest.TestCase):
    """The adaptive tiering logic must classify hardware correctly,
    since every threshold decision downstream depends on it."""

    def test_low_spec(self):
        self.assertEqual(sysdiag.classify_machine({"ram_total_gb": 4}), "low-spec")
        self.assertEqual(sysdiag.classify_machine({"ram_total_gb": 2}), "low-spec")

    def test_standard(self):
        self.assertEqual(sysdiag.classify_machine({"ram_total_gb": 8}), "standard")
        self.assertEqual(sysdiag.classify_machine({"ram_total_gb": 16}), "standard")

    def test_high_spec(self):
        self.assertEqual(sysdiag.classify_machine({"ram_total_gb": 32}), "high-spec")

    def test_server_grade(self):
        self.assertEqual(sysdiag.classify_machine({"ram_total_gb": 128}), "server-grade")

    def test_unknown_when_ram_missing(self):
        self.assertEqual(sysdiag.classify_machine({"ram_total_gb": None}), "unknown")


class TestAdaptiveDefaults(unittest.TestCase):
    """Different machine tiers must produce genuinely different
    thresholds -- this is the core 'adaptive' behaviour of the tool."""

    def test_low_spec_relaxes_cpu_and_ram_but_tightens_disk(self):
        cfg = sysdiag.default_config_for({"ram_total_gb": 4})
        th = cfg["thresholds"]
        self.assertEqual(th["cpu_warn_pct"], 85)
        self.assertEqual(th["disk_free_gb_warn"], 3)

    def test_server_grade_is_stricter(self):
        cfg = sysdiag.default_config_for({"ram_total_gb": 128})
        th = cfg["thresholds"]
        self.assertEqual(th["cpu_warn_pct"], 65)
        self.assertEqual(th["disk_free_gb_warn"], 25)

    def test_standard_uses_base_thresholds(self):
        cfg = sysdiag.default_config_for({"ram_total_gb": 8})
        th = cfg["thresholds"]
        self.assertEqual(th["cpu_warn_pct"], 75)
        self.assertEqual(th["disk_free_gb_warn"], 10)

    def test_tiers_produce_different_configs(self):
        low = sysdiag.default_config_for({"ram_total_gb": 4})
        server = sysdiag.default_config_for({"ram_total_gb": 128})
        self.assertNotEqual(low["thresholds"], server["thresholds"])


class TestConfigValueParsing(unittest.TestCase):
    """set_config_value must coerce types correctly and reject bad input."""

    def setUp(self):
        self.cfg = sysdiag.default_config_for({"ram_total_gb": 8})
        # avoid touching the real config file on disk during tests
        patcher = patch.object(sysdiag, "save_config", lambda cfg: None)
        self.addCleanup(patcher.stop)
        patcher.start()

    def test_integer_coercion(self):
        cfg = sysdiag.set_config_value(self.cfg, "cpu_warn_pct=50")
        self.assertEqual(cfg["thresholds"]["cpu_warn_pct"], 50)
        self.assertIsInstance(cfg["thresholds"]["cpu_warn_pct"], int)

    def test_float_coercion(self):
        cfg = sysdiag.set_config_value(self.cfg, "disk_free_gb_warn=5.5")
        self.assertEqual(cfg["thresholds"]["disk_free_gb_warn"], 5.5)

    def test_boolean_coercion(self):
        cfg = sysdiag.set_config_value(self.cfg, "color_output=false")
        self.assertIs(cfg["preferences"]["color_output"], False)

    def test_malformed_input_is_ignored(self):
        before = json.dumps(self.cfg)
        cfg = sysdiag.set_config_value(self.cfg, "no_equals_sign_here")
        self.assertEqual(json.dumps(cfg), before)

    def test_unknown_key_added_to_preferences(self):
        cfg = sysdiag.set_config_value(self.cfg, "custom_key=42")
        self.assertEqual(cfg["preferences"]["custom_key"], 42)


class TestHealthScore(unittest.TestCase):
    """Health score must reflect severity and weighting correctly."""

    def test_all_ok_scores_100(self):
        results = [
            {"name": "CPU usage", "level": "OK", "message": "", "tip": None},
            {"name": "Memory usage", "level": "OK", "message": "", "tip": None},
        ]
        self.assertEqual(sysdiag.compute_health_score(results), 100)

    def test_critical_issue_drops_score(self):
        results = [
            {"name": "CPU usage", "level": "CRIT", "message": "", "tip": None},
        ]
        self.assertEqual(sysdiag.compute_health_score(results), 0)

    def test_warning_is_penalized_less_than_critical(self):
        warn_results = [{"name": "CPU usage", "level": "WARN", "message": "", "tip": None}]
        crit_results = [{"name": "CPU usage", "level": "CRIT", "message": "", "tip": None}]
        warn_score = sysdiag.compute_health_score(warn_results)
        crit_score = sysdiag.compute_health_score(crit_results)
        self.assertGreater(warn_score, crit_score)

    def test_empty_results_scores_100(self):
        self.assertEqual(sysdiag.compute_health_score([]), 100)


class TestWorstLevel(unittest.TestCase):
    def test_finds_the_most_severe_level(self):
        results = [
            {"name": "a", "level": "OK", "message": "", "tip": None},
            {"name": "b", "level": "WARN", "message": "", "tip": None},
            {"name": "c", "level": "CRIT", "message": "", "tip": None},
        ]
        self.assertEqual(sysdiag._worst_level(results), "CRIT")

    def test_all_ok_returns_ok(self):
        results = [{"name": "a", "level": "OK", "message": "", "tip": None}]
        self.assertEqual(sysdiag._worst_level(results), "OK")


class TestExportReport(unittest.TestCase):
    """Exported reports must be valid and contain the expected data,
    across every supported format."""

    def setUp(self):
        self.info = {"hostname": "test-host", "os": "Linux", "os_release": "1.0"}
        self.cfg = sysdiag.default_config_for({"ram_total_gb": 8})
        self.results = [
            {"name": "CPU usage", "level": "OK", "message": "10%", "tip": None},
            {"name": "Disk usage", "level": "WARN", "message": "85%", "tip": "Free up space"},
        ]
        self.score = 75

    def test_json_export_is_valid_and_complete(self, tmp_path=Path("/tmp/test_report.json")):
        sysdiag.export_report(self.info, self.results, self.cfg, self.score, tmp_path)
        data = json.loads(tmp_path.read_text())
        self.assertEqual(data["health_score"], 75)
        self.assertEqual(len(data["checks"]), 2)
        tmp_path.unlink()

    def test_markdown_export_contains_table(self, tmp_path=Path("/tmp/test_report.md")):
        sysdiag.export_report(self.info, self.results, self.cfg, self.score, tmp_path)
        content = tmp_path.read_text()
        self.assertIn("| CPU usage | OK | 10% |", content)
        self.assertIn("Free up space", content)
        tmp_path.unlink()

    def test_txt_export_contains_score(self, tmp_path=Path("/tmp/test_report.txt")):
        sysdiag.export_report(self.info, self.results, self.cfg, self.score, tmp_path)
        content = tmp_path.read_text()
        self.assertIn("Health score: 75/100", content)
        tmp_path.unlink()


if __name__ == "__main__":
    unittest.main(verbosity=2)
