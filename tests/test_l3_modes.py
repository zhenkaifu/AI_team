import copy
import unittest
from pathlib import Path
from unittest.mock import patch

import run


class L3ModeTests(unittest.TestCase):
    def setUp(self):
        self.cfg = run.normalize_l3_config(copy.deepcopy(run.DEFAULT_CONFIG))
        self.local_cmd = copy.deepcopy(run.DEFAULT_CONFIG["l3_cmd"])
        self.cloud_cmd = copy.deepcopy(run.DEFAULT_CONFIG["l3b_cmd"])
        self.kimi_cmd = copy.deepcopy(run.DEFAULT_CONFIG["l3_kimi_cmd"])

    def test_default_hybrid_uses_local_a_and_cloud_b(self):
        self.assertEqual(self.cfg["l3_mode"], "hybrid")
        self.assertEqual(self.cfg["l3a_cmd"], self.local_cmd)
        self.assertEqual(self.cfg["l3b_cmd"], self.cloud_cmd)
        self.assertTrue(run.l3_parallel_enabled(self.cfg))

        first_cmd, _role, first_cloud = run.select_l3_cmd(self.cfg, {"retries": 0})
        retry_cmd, _retry_role, retry_cloud = run.select_l3_cmd(self.cfg, {"retries": 1})
        self.assertEqual(first_cmd, self.local_cmd)
        self.assertFalse(first_cloud)
        self.assertEqual(retry_cmd, self.cloud_cmd)
        self.assertTrue(retry_cloud)
        second_deepseek, _, _ = run.select_l3_cmd(self.cfg, {"retries": 2})
        kimi_cmd, kimi_role, kimi_cloud = run.select_l3_cmd(self.cfg, {"retries": 3})
        self.assertEqual(second_deepseek, self.cloud_cmd)
        self.assertEqual(kimi_cmd, self.kimi_cmd)
        self.assertEqual(kimi_role, "L3-kimi")
        self.assertTrue(kimi_cloud)

    def test_local_first_escalates_after_two_failures_per_engine(self):
        self.cfg["l3_mode"] = "local"
        self.cfg = run.normalize_l3_config(self.cfg)

        self.assertFalse(self.cfg["parallel_l3_split"])
        self.assertFalse(run.l3_parallel_enabled(self.cfg, override=True))
        self.assertEqual(self.cfg["l3a_cmd"], self.local_cmd)
        self.assertEqual(self.cfg["l3b_cmd"], self.local_cmd)
        for failures in (0, 1):
            cmd, role, is_cloud = run.select_l3_cmd(self.cfg, {"retries": failures})
            self.assertEqual(cmd, self.local_cmd)
            self.assertEqual(role, "L3-code")
            self.assertFalse(is_cloud)
        for failures in (2, 3):
            cmd, role, is_cloud = run.select_l3_cmd(self.cfg, {"retries": failures})
            self.assertEqual(cmd, self.cloud_cmd)
            self.assertEqual(role, "L3-fix")
            self.assertTrue(is_cloud)
        for failures in (4, 5):
            cmd, role, is_cloud = run.select_l3_cmd(self.cfg, {"retries": failures})
            self.assertEqual(cmd, self.kimi_cmd)
            self.assertEqual(role, "L3-kimi")
            self.assertTrue(is_cloud)

    def test_cloud_escalates_to_kimi_after_two_deepseek_failures(self):
        self.cfg["l3_mode"] = "cloud"
        self.cfg = run.normalize_l3_config(self.cfg)

        self.assertEqual(self.cfg["l3a_cmd"], self.cloud_cmd)
        self.assertEqual(self.cfg["l3b_cmd"], self.cloud_cmd)
        self.assertTrue(run.l3_parallel_enabled(self.cfg))
        for failures in (0, 1):
            cmd, _role, _ = run.select_l3_cmd(self.cfg, {"retries": failures})
            self.assertEqual(cmd, self.cloud_cmd)
        for failures in (2, 3):
            cmd, role, is_cloud = run.select_l3_cmd(self.cfg, {"retries": failures})
            self.assertEqual(cmd, self.kimi_cmd)
            self.assertEqual(role, "L3-kimi")
            self.assertTrue(is_cloud)

    @patch("run.has_head_commit")
    @patch("run.l3_code", return_value=(False, "", ""))
    def test_all_local_parallel_entry_merges_into_single_l3(self, l3_code, has_head_commit):
        self.cfg["l3_mode"] = "local"
        task = {"id": "T1"}

        result = run.l3_parallel_code(Path("/repo"), self.cfg, task, 1, ["app.py"], ["test_app.py"], None)

        self.assertEqual(result, (False, "", ""))
        l3_code.assert_called_once_with(Path("/repo"), self.cfg, task, None)
        has_head_commit.assert_not_called()

    def test_switching_modes_preserves_both_command_sets_and_other_roles(self):
        original = copy.deepcopy(self.cfg)
        local_cmd = copy.deepcopy(self.cfg["l3_local_cmd"])
        cloud_cmd = copy.deepcopy(self.cfg["l3_deepseek_cmd"])

        self.cfg["l3_mode"] = "cloud"
        self.cfg = run.normalize_l3_config(self.cfg)
        self.assertEqual(self.cfg["l3_local_cmd"], local_cmd)
        self.assertEqual(self.cfg["l3_deepseek_cmd"], cloud_cmd)

        self.cfg["l3_mode"] = "local"
        self.cfg = run.normalize_l3_config(self.cfg)
        self.assertEqual(self.cfg["l3_local_cmd"], local_cmd)
        self.assertEqual(self.cfg["l3_deepseek_cmd"], cloud_cmd)
        for key in ("l1_cmd", "l2_cmd", "final_review_cmd", "r_cmd"):
            self.assertEqual(self.cfg[key], original[key])

    def test_kimi_escalation_uses_dedicated_model_role(self):
        self.cfg["role_models"]["l3_kimi"] = "kimi-k2.5"

        cmd, active_model = run._apply_role_model(self.kimi_cmd, "L3-kimi", self.cfg)

        self.assertEqual(active_model, "kimi-k2.5")
        self.assertIn("--model", cmd)
        self.assertIn("kimi-k2.5", cmd)
        self.assertNotIn("deepseek-chat", cmd)

    def test_legacy_configuration_infers_supported_mode(self):
        local_old = {"l3_cmd": self.local_cmd}
        hybrid_old = {"l3a_cmd": self.local_cmd, "l3b_cmd": self.cloud_cmd}
        cloud_old = {"l3a_cmd": self.cloud_cmd, "l3b_cmd": self.cloud_cmd}

        self.assertEqual(run.infer_l3_mode(local_old), "local")
        self.assertEqual(run.infer_l3_mode(hybrid_old), "hybrid")
        self.assertEqual(run.infer_l3_mode(cloud_old), "cloud")
        self.assertEqual(run.infer_l3_mode({}), "hybrid")


if __name__ == "__main__":
    unittest.main()
