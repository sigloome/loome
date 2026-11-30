"""Profiles (profiles/README.md): every profile is stricter than its base, never looser.

Checks each profile.json against the environment it runs in, and restores the product
manager's environment fragment through a real `loome restore --env colleague` with a fake
HOME and CODEX_HOME.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_environment_profiles import ProfileTestCase  # noqa: E402
from test_install import REPO  # noqa: E402

sys.path.insert(0, str(REPO / "install"))

from loome_install import permissions, posture  # noqa: E402

PROFILES = REPO / "profiles"
KEYS = {"description", "kind", "environment", "rules", "skills", "env"}


def profiles() -> dict[str, dict]:
    return {p.parent.name: json.loads(p.read_text()) for p in sorted(PROFILES.glob("*/profile.json"))}


def skill_names() -> set[str]:
    return {p.parent.name for p in REPO.glob("core/skills/*/SKILL.md")} | {
        p.parent.name for p in REPO.glob("adapters/*/skills/*/SKILL.md")}


class ProfileShapeTests(unittest.TestCase):
    def test_there_is_a_product_manager_profile(self):
        self.assertIn("product-manager", profiles())

    def test_every_profile_is_stricter_than_its_environment(self):
        known = skill_names()
        for name, prof in profiles().items():
            with self.subTest(profile=name):
                self.assertEqual(set(prof) - KEYS, set())
                self.assertIn(prof["kind"], ("project", "role"))
                env_name = prof["environment"]
                self.assertTrue((REPO / "core/environments" / f"{env_name}.json").is_file())
                self.assertTrue((PROFILES / name / prof["rules"]).is_file())
                for group in ("use", "not_for"):
                    self.assertEqual(set(prof["skills"].get(group, [])) - known, set(), group)
                env = prof.get("env", {})
                self.assertEqual(set(env) - {"permissions", "posture"}, set())
                self.assertEqual(posture.loosening(posture.check(env.get("posture"), env_name)), [])
                policy = permissions.check(env.get("permissions", {}), f"profile {name}")
                for section in permissions.SECTIONS:
                    self.assertEqual(policy[section]["allow"], [], f"{section}: a profile adds no allow rules")

    def test_the_colleague_environment_stays_non_relaxed(self):
        colleague = json.loads((REPO / "core/environments/colleague.json").read_text())
        self.assertEqual(posture.loosening(colleague.get("posture") or {}), [])
        policy = permissions.check(colleague.get("permissions", {}), "colleague")
        self.assertEqual([policy[s]["allow"] for s in permissions.SECTIONS], [[], [], []])

    def test_pm_profile_forbids_technical_decisions_during_prototyping(self):
        pm_rules = (PROFILES / "product-manager" / "README.md").read_text(encoding="utf-8")
        self.assertIn("PM-10", pm_rules)
        self.assertIn("no pure technical decision", pm_rules.lower())
        self.assertIn("candidates", pm_rules)
        self.assertIn("switchable", pm_rules)

        flow_doc = (REPO / "core/delivery-workflow/docs/prototype-flow.md").read_text(encoding="utf-8")
        self.assertIn("PF-06", flow_doc)
        self.assertIn("Autonomous technical choices during prototyping", flow_doc)
        self.assertIn("candidates", flow_doc)


class ProductManagerRestoreTests(ProfileTestCase):
    def test_the_env_fragment_restores_as_the_colleague_environment(self):
        prof = profiles()["product-manager"]
        self.profile("colleague", prof["env"])
        self.ok(self.restore("colleague"))
        perms = self.settings()["permissions"]
        for words in prof["env"]["permissions"]["commands"]["ask"]:
            self.assertIn("Bash(" + " ".join(words) + ":*)", perms["ask"])
        self.assertEqual(perms["defaultMode"], "default")
        self.assertNotIn("Edit(./**)", perms.get("allow", []))  # the local project-edit allow is not here
        self.ok(self.loome("doctor"))


if __name__ == "__main__":
    unittest.main()
