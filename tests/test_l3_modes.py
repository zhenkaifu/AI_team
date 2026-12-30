import copy
import unittest

import run


class L3ModeTests(unittest.TestCase):
    """验证当前单 L3 三模式（cloud / hybrid / local）路由、升级与旧配置迁移逻辑。"""

    def setUp(self):
        self.cfg = run.normalize_l3_config(copy.deepcopy(run.DEFAULT_CONFIG))
        self.local_cmd = copy.deepcopy(run.DEFAULT_LOCAL_L3_CMD)
        self.cloud_cmd = copy.deepcopy(run.DEFAULT_CONFIG["l3_cmd"])
        self.kimi_cmd = copy.deepcopy(run.DEFAULT_CONFIG["l3_kimi_cmd"])

    def test_default_cloud_mode_uses_single_deepseek_then_escalates_to_kimi(self):
        self.assertEqual(self.cfg["l3_mode"], "cloud")
        self.assertEqual(self.cfg["l3_cmd"], self.cloud_cmd)
        self.assertNotIn("l3a_cmd", self.cfg)
        self.assertNotIn("l3b_cmd", self.cfg)

        first_cmd, first_role, first_cloud = run.select_l3_cmd(self.cfg, {"retries": 0})
        self.assertEqual(first_cmd, self.cloud_cmd)
        self.assertEqual(first_role, "L3-code")
        self.assertFalse(first_cloud)

        for failures in (1, 2):
            retry_cmd, retry_role, retry_cloud = run.select_l3_cmd(self.cfg, {"retries": failures})
            self.assertEqual(retry_cmd, self.cloud_cmd)
            self.assertEqual(retry_role, "L3-fix")
            self.assertTrue(retry_cloud)

        for failures in (3, 4):
            kimi_cmd, kimi_role, kimi_cloud = run.select_l3_cmd(self.cfg, {"retries": failures})
            self.assertEqual(kimi_cmd, self.kimi_cmd)
            self.assertEqual(kimi_role, "L3-kimi")
            self.assertTrue(kimi_cloud)

    def test_hybrid_mode_starts_local_then_escalates_to_deepseek_and_kimi(self):
        self.cfg["l3_mode"] = "hybrid"
        self.cfg = run.normalize_l3_config(self.cfg)
        self.assertEqual(self.cfg["l3_cmd"], self.local_cmd)

        first_cmd, first_role, first_cloud = run.select_l3_cmd(self.cfg, {"retries": 0})
        self.assertEqual(first_cmd, self.local_cmd)
        self.assertEqual(first_role, "L3-code")
        self.assertFalse(first_cloud)

        retry_cmd, retry_role, retry_cloud = run.select_l3_cmd(self.cfg, {"retries": 1})
        self.assertEqual(retry_cmd, self.cloud_cmd)
        self.assertEqual(retry_role, "L3-fix")
        self.assertTrue(retry_cloud)

        kimi_cmd, kimi_role, kimi_cloud = run.select_l3_cmd(self.cfg, {"retries": 4})
        self.assertEqual(kimi_cmd, self.kimi_cmd)
        self.assertEqual(kimi_role, "L3-kimi")
        self.assertTrue(kimi_cloud)

    def test_local_first_escalates_after_two_local_failures(self):
        self.cfg["l3_mode"] = "local"
        self.cfg = run.normalize_l3_config(self.cfg)
        self.assertEqual(self.cfg["l3_cmd"], self.local_cmd)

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

    def test_switching_modes_preserves_both_command_sets_and_other_roles(self):
        original = copy.deepcopy(self.cfg)
        local_cmd = copy.deepcopy(self.cfg["l3_local_cmd"])
        cloud_cmd = copy.deepcopy(self.cfg["l3_deepseek_cmd"])

        self.cfg["l3_mode"] = "hybrid"
        self.cfg = run.normalize_l3_config(self.cfg)
        self.assertEqual(self.cfg["l3_local_cmd"], local_cmd)
        self.assertEqual(self.cfg["l3_deepseek_cmd"], cloud_cmd)

        self.cfg["l3_mode"] = "local"
        self.cfg = run.normalize_l3_config(self.cfg)
        self.assertEqual(self.cfg["l3_local_cmd"], local_cmd)
        self.assertEqual(self.cfg["l3_deepseek_cmd"], cloud_cmd)

        self.cfg["l3_mode"] = "cloud"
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

    def test_legacy_configuration_infers_supported_mode_and_strips_ab_keys(self):
        local_old = {"l3_cmd": self.local_cmd}
        hybrid_old = {"l3a_cmd": self.local_cmd, "l3b_cmd": self.cloud_cmd}
        cloud_old = {"l3a_cmd": self.cloud_cmd, "l3b_cmd": self.cloud_cmd}

        self.assertEqual(run.infer_l3_mode(local_old), "local")
        self.assertEqual(run.infer_l3_mode(hybrid_old), "hybrid")
        self.assertEqual(run.infer_l3_mode(cloud_old), "cloud")
        self.assertEqual(run.infer_l3_mode({}), "cloud")

        migrated = run.normalize_l3_config(copy.deepcopy(hybrid_old))
        self.assertEqual(migrated["l3_mode"], "hybrid")
        self.assertNotIn("l3a_cmd", migrated)
        self.assertNotIn("l3b_cmd", migrated)


if __name__ == "__main__":
    unittest.main()
