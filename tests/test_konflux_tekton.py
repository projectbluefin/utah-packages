"""Isolation and drift invariants for the Konflux Pipelines-as-Code config.

Pull-request PipelineRuns run untrusted code. They must never be able to
write shared state: no privileged step, no registry secret, no registry
push, no main-branch tags, no shared cache PVC and no zot cache publish.
Push-to-main remains the dual-run build and keeps the shared registry/cache
behaviour, with cache publication gated on CACHE_PUBLISH.
"""
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TEKTON = ROOT / ".tekton"
PIN = (ROOT / "config" / "buildroot-image").read_text().strip()
LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def load_all(path: Path) -> list[dict]:
    return list(yaml.load_all(path.read_text(), Loader=LOADER))


def push_files() -> list[Path]:
    return sorted(TEKTON.glob("rpms-on-push*.yaml"))


def pr_files() -> list[Path]:
    return sorted(TEKTON.glob("rpms-on-pull-request*.yaml"))


def build_params(task: dict) -> dict[str, str]:
    return {p["name"]: str(p.get("value", "")) for p in task.get("params", [])}


class GeneratedTektonTests(unittest.TestCase):
    def test_generated_files_are_in_sync_with_the_cohort(self):
        result = subprocess.run(
            ["python3", str(ROOT / "tools" / "gen_tekton.py"), "--check"],
            capture_output=True, text=True, cwd=ROOT,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_every_pr_and_push_run_covers_the_same_cohort(self):
        pr = [doc for path in pr_files() for doc in load_all(path) if doc]
        push = [doc for path in push_files() for doc in load_all(path) if doc]
        self.assertEqual(len(pr), 399)
        self.assertEqual(len(push), 399)
        pr_packages = {
            build_params(doc["spec"]["pipelineSpec"]["tasks"][1])["PACKAGE"]
            for doc in pr
        }
        push_packages = {
            build_params(doc["spec"]["pipelineSpec"]["tasks"][1])["PACKAGE"]
            for doc in push
        }
        self.assertEqual(len(pr_packages), 399)
        self.assertEqual(pr_packages, push_packages)
        for package in pr_packages:
            self.assertTrue((ROOT / "packages" / package).is_dir(), package)

    def test_generated_files_stay_under_the_pac_size_limit(self):
        for path in (*pr_files(), *push_files()):
            self.assertLess(path.stat().st_size, 512 * 1024, path)

    def test_step_images_mirror_config_buildroot_image(self):
        for path in (*pr_files(), *push_files()):
            for doc in load_all(path):
                if not doc:
                    continue
                for task in doc["spec"]["pipelineSpec"]["tasks"]:
                    for step in task.get("taskSpec", {}).get("steps", []):
                        self.assertEqual(step["image"], PIN, path)
        for task_file in ("build-rpm-package.yaml", "build-rpm-package-pr.yaml"):
            task = load_all(TEKTON / "tasks" / task_file)[0]
            for step in task["spec"]["steps"]:
                self.assertEqual(step["image"], PIN, task_file)


class PullRequestIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = [doc for path in pr_files() for doc in load_all(path) if doc]
        cls.task = load_all(TEKTON / "tasks" / "build-rpm-package-pr.yaml")[0]

    def test_pr_runs_use_the_unprivileged_pr_task(self):
        for doc in self.docs:
            self.assertEqual(
                doc["metadata"]["annotations"]["pipelinesascode.tekton.dev/task"],
                ".tekton/tasks/build-rpm-package-pr.yaml",
            )
            task = doc["spec"]["pipelineSpec"]["tasks"][1]
            self.assertEqual(task["taskRef"]["name"], "build-rpm-package-pr")

    def test_pr_runs_clone_the_pr_source_repository(self):
        for doc in self.docs:
            params = {
                p["name"]: p.get("value", "")
                for p in doc["spec"]["params"]
            }
            self.assertEqual(params["git-url"], "{{ source_url }}")

    def test_pr_runs_have_no_registry_or_main_tag_param(self):
        for doc in self.docs:
            params = {
                p["name"]: p.get("value", "")
                for p in doc["spec"].get("params", [])
            }
            self.assertNotIn("output-image", params)
            rendered = yaml.safe_dump(doc)
            self.assertNotIn("--main", rendered)
            self.assertNotIn("{{ registry }}", rendered)
            self.assertNotIn("internal-registry-client-auth", rendered)

    def test_pr_runs_do_not_mount_shared_cache_or_secrets(self):
        for doc in self.docs:
            spec = doc["spec"]
            ws = {w["name"] for w in spec["pipelineSpec"]["workspaces"]}
            self.assertEqual(ws, {"source"})
            self.assertEqual(
                {w["name"] for w in spec["workspaces"]}, {"source"}
            )
            self.assertNotIn("results", spec["pipelineSpec"])
            rendered = yaml.safe_dump(doc)
            self.assertNotIn("konflux-build-cache-scratch", rendered)
            self.assertNotIn("privileged", rendered)
            self.assertNotIn("persistentVolumeClaim", rendered)
            self.assertEqual(
                list(spec["workspaces"][0]["volumeClaimTemplate"]["spec"]["resources"]["requests"]),
                ["storage"],
            )

    def test_pr_task_is_unprivileged_and_has_no_secret_or_cache(self):
        rendered = yaml.safe_dump(self.task)
        self.assertNotIn("securityContext", rendered)
        self.assertNotIn("volumeMounts", rendered)
        self.assertNotIn("internal-registry-client-auth", rendered)
        self.assertNotIn("CACHE_REGISTRY", rendered)
        self.assertNotIn("utah-packages-cache", rendered)
        self.assertNotIn("zot", rendered)
        self.assertNotIn("oras push", rendered)
        self.assertNotIn("volumes", self.task["spec"])

    def test_pr_task_builds_with_the_unprivileged_container_lane(self):
        script = "\n".join(step.get("script", "") for step in self.task["spec"]["steps"])
        self.assertIn("bash -ex /tools/build_container.sh", script)
        self.assertNotIn("hermetic_build.sh", script)
        self.assertNotIn("/var/lib/containers", script)
        self.assertNotIn("CACHE_ENABLED", script)


class PushDualRunTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = [doc for path in push_files() for doc in load_all(path) if doc]
        cls.task = load_all(TEKTON / "tasks" / "build-rpm-package.yaml")[0]

    def test_push_runs_keep_the_main_output_image_and_internal_registry(self):
        for doc in self.docs:
            params = {
                p["name"]: p.get("value", "")
                for p in doc["spec"]["params"]
            }
            self.assertEqual(params["git-url"], "{{ repo_url }}")
            self.assertIn("output-image", params)
            # The image repository is the lower-case package name with
            # underscores intact; the PipelineRun slug uses hyphens.
            built = build_params(doc["spec"]["pipelineSpec"]["tasks"][1])["PACKAGE"]
            self.assertEqual(
                params["output-image"],
                f"{{{{ registry }}}}/default-tenant/{built.lower()}--main",
            )

    def test_push_runs_enable_cache_publish_and_mount_the_shared_cache(self):
        for doc in self.docs:
            task = doc["spec"]["pipelineSpec"]["tasks"][1]
            self.assertEqual(build_params(task)["CACHE_PUBLISH"], "1")
            self.assertEqual(task["taskRef"]["name"], "build-rpm-package")
            ws_names = {w["name"] for w in doc["spec"]["pipelineSpec"]["workspaces"]}
            self.assertEqual(ws_names, {"source", "cache"})
            cache_ws = [w for w in doc["spec"]["workspaces"] if w["name"] == "cache"]
            self.assertEqual(
                cache_ws[0]["persistentVolumeClaim"]["claimName"],
                "konflux-build-cache-scratch",
            )

    def test_push_task_is_privileged_with_registry_secret_and_gated_cache_publish(self):
        steps = {step["name"]: step for step in self.task["spec"]["steps"]}
        self.assertTrue(steps["build"].get("securityContext", {}).get("privileged"))
        volumes = {v["name"]: v for v in self.task["spec"]["volumes"]}
        self.assertEqual(
            volumes["registry-auth"]["secret"]["secretName"],
            "internal-registry-client-auth",
        )
        self.assertIn("registry-auth", [m["name"] for m in steps["push"]["volumeMounts"]])
        params = {p["name"]: p for p in self.task["spec"]["params"]}
        self.assertEqual(params["CACHE_PUBLISH"]["default"], "0")
        self.assertIn('"$(params.CACHE_PUBLISH)" = "1"', steps["push"]["script"])


if __name__ == "__main__":
    unittest.main()
