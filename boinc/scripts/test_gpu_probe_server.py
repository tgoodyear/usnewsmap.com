"""The probe server's built-in templates stay in step with boinc/apps (#1435)."""
import importlib.util
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load():
    spec = importlib.util.spec_from_file_location("gpu_probe_server", HERE / "gpu_probe_server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TemplateTest(unittest.TestCase):
    def test_qwen_output_template_matches_the_app_template(self):
        # ensure_qwen_campaigns writes it over templates/usnm_qwen_out, so a stale copy would
        # bring back an older upload limit.
        self.assertEqual(load().TEMPLATE_QWEN_OUT, (HERE.parent / "apps" / "usnm_qwen_out").read_text())

    def test_the_probe_keeps_the_configured_cpu_limit(self):
        # The probe rewrites the live config.xml, so a value of its own would undo the template's.
        # 17 is neither the old value nor the template's.
        limit = "<max_wus_in_progress>17</max_wus_in_progress>"
        self.assertIn(limit, load()._patch_scheduler_config_xml(f"<config>{limit}</config>"))


if __name__ == "__main__":
    unittest.main()
