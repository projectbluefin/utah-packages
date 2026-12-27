"""Scope and drift invariants for the Konflux Pipelines-as-Code config.

Konflux runs push-to-main (publishing) builds only. Pull-request validation
is GitHub Actions' job, so no PipelineRun may trigger on pull_request: a
config/ or tools/ PR would otherwise fan out the whole cohort on the cluster.
Push-to-main keeps the shared registry/cache behaviour, with cache
publication gated on CACHE_PUBLISH.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

from tools.gen_tekton import BUILD_CONFIG_PATHS, SLOW_PACKAGES
from tools.package_cache_key import BUILD_TOOLS

ROOT = Path(__file__).resolve().parents[1]
TEKTON = ROOT / ".tekton"
PIN = (ROOT / "config" / "konflux-tools-image").read_text().strip()
LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def load_all(path: Path) -> list[dict]:
    return list(yaml.load_all(path.read_text(), Loader=LOADER))


def push_files() -> list[Path]:
    return sorted(TEKTON.glob("rpms-on-push*.yaml"))


def build_params(task: dict) -> dict[str, str]:
    return {p["name"]: str(p.get("value", "")) for p in task.get("params", [])}


class GeneratedTektonTests(unittest.TestCase):
    def test_generated_files_are_in_sync_with_the_cohort(self):
        result = subprocess.run(
            ["python3", str(ROOT / "tools" / "gen_tekton.py"), "--check"],
            capture_output=True, text=True, cwd=ROOT,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_push_runs_cover_the_cohort(self):
        push = [doc for path in push_files() for doc in load_all(path) if doc]
        self.assertEqual(len(push), 399)
        packages = {
            build_params(doc["spec"]["pipelineSpec"]["tasks"][1])["PACKAGE"]
            for doc in push
        }
        self.assertEqual(len(packages), 399)
        for package in packages:
            self.assertTrue((ROOT / "packages" / package).is_dir(), package)

    def test_generated_files_stay_under_the_pac_size_limit(self):
        for path in push_files():
            self.assertLess(path.stat().st_size, 512 * 1024, path)

    def test_step_image_is_a_digest_pinned_konflux_tools_image(self):
        self.assertRegex(
            PIN,
            r"^ghcr\.io/projectbluefin/utah-konflux-tools:[^@\s]+@sha256:[0-9a-f]{64}$",
        )

    def test_no_step_installs_packages_at_run_time(self):
        for path in TEKTON.rglob("*.yaml"):
            for line in path.read_text().splitlines():
                if line.lstrip().startswith("#"):
                    continue
                self.assertNotRegex(line, r"\b(dnf|yum|microdnf)\b.*\binstall\b", path)

    def test_step_images_use_config_konflux_tools_image(self):
        for path in push_files():
            for doc in load_all(path):
                if not doc:
                    continue
                for task in doc["spec"]["pipelineSpec"]["tasks"]:
                    for step in task.get("taskSpec", {}).get("steps", []):
                        self.assertEqual(step["image"], PIN, path)
        for task_path in sorted((TEKTON / "tasks").glob("*.yaml")):
            task = load_all(task_path)[0]
            for step in task["spec"]["steps"]:
                self.assertEqual(step["image"], PIN, task_path.name)


class PushOnlyScopeTests(unittest.TestCase):
    def test_no_pipelinerun_triggers_on_pull_request(self):
        for path in TEKTON.glob("*.yaml"):
            for doc in load_all(path):
                if not doc or doc.get("kind") != "PipelineRun":
                    continue
                annotations = doc["metadata"].get("annotations", {})
                self.assertEqual(
                    annotations.get("pipelinesascode.tekton.dev/on-event"),
                    "[push]", f"{path.name}: {doc['metadata']['name']}",
                )
                self.assertNotIn(
                    "pipelinesascode.tekton.dev/on-cel-expression", annotations
                )

    def test_only_push_pipelinerun_files_are_generated(self):
        self.assertEqual(
            sorted(p.name for p in TEKTON.glob("rpms-on-*.yaml")),
            [p.name for p in push_files()],
        )
        self.assertEqual(
            sorted(p.name for p in (TEKTON / "tasks").glob("*.yaml")),
            ["build-rpm-package.yaml", "sync-factory-repo.yaml"],
        )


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

    def test_every_run_asks_whether_its_own_package_changed(self):
        for doc in self.docs:
            clone, build = doc["spec"]["pipelineSpec"]["tasks"]
            package = build_params(build)["PACKAGE"]
            script = clone["taskSpec"]["steps"][0]["script"]
            self.assertEqual(clone["taskSpec"]["results"], [{"name": "changed"}])
            self.assertTrue(script.endswith(
                f"python3 tools/konflux_changed.py '{package}' > \"$(results.changed.path)\"\n"), package)
            # `notin false`, so any other value builds.
            self.assertEqual(build["when"], [{
                "input": "$(tasks.clone.results.changed)", "operator": "notin", "values": ["false"]}])

    def test_only_slow_packages_ignore_the_shared_build_files(self):
        shared = [*BUILD_TOOLS, *BUILD_CONFIG_PATHS]
        slow = set()
        for doc in self.docs:
            built = build_params(doc["spec"]["pipelineSpec"]["tasks"][1])["PACKAGE"]
            listed = doc["metadata"]["annotations"][
                "pipelinesascode.tekton.dev/on-path-change"].strip("[]").split(", ")
            if listed == [f"packages/{built}/**", "config/buildroot-image", ".tekton/**"]:
                slow.add(built)
            else:
                self.assertEqual(listed, [f"packages/{built}/**", *shared, ".tekton/**"], built)
        self.assertEqual(slow, SLOW_PACKAGES)
        self.assertEqual(slow, {"webkitgtk"})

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

    def test_build_replaces_the_image_directories_before_linking_them(self):
        # The tools image ships both paths as directories; ln -sfn into a
        # directory nests the link and every build misses the shared cache.
        script = next(s["script"] for s in self.task["spec"]["steps"] if s["name"] == "build")
        lines = [line.strip() for line in script.splitlines()]
        link = lines.index('ln -sfn "$PWD/work/containers" /var/lib/containers')
        self.assertEqual(lines[link - 1], "rm -rf /var/lib/containers")
        # The cluster mounts a volume on /var/lib/mock; removing a mount
        # point fails the step (#1596).
        self.assertIn(
            "if ! mountpoint -q /var/lib/mock; then rm -rf /var/lib/mock; "
            'ln -sfn "$PWD/work/mock" /var/lib/mock; fi',
            lines,
        )
        self.assertEqual(script.count("rm -rf /var/lib/mock"), 1)

    def test_build_fails_closed_when_factory_repo_is_missing(self):
        script = next(s["script"] for s in self.task["spec"]["steps"] if s["name"] == "build")
        self.assertNotIn("WARNING: no factory tree", script)
        self.assertIn(
            'if [ "$(workspaces.cache.bound)" != "true" ] || '
            '[ ! -f "$(workspaces.cache.path)/factory/repodata/repomd.xml" ]; then',
            script,
        )
        self.assertIn("exit 1", script.split("FACTORY_DIR=")[0])
        # Pin the build to one canonical release directory across lock + build.
        self.assertIn('FACTORY_DIR="$(readlink -f "$(workspaces.cache.path)/factory")"', script)
        self.assertIn('ln -sfn "$FACTORY_DIR" work/factory', script)

    def test_sync_factory_repo_task_is_unprivileged_and_runs_in_repo_tool(self):
        sync_task = load_all(TEKTON / "tasks" / "sync-factory-repo.yaml")[0]
        self.assertEqual(sync_task["metadata"]["name"], "sync-factory-repo")
        steps = sync_task["spec"]["steps"]
        self.assertEqual(len(steps), 1)
        step = steps[0]
        self.assertFalse(step.get("securityContext", {}).get("privileged", False))
        script = step["script"]
        self.assertIn("python3 tools/konflux_factory_repo.py", script)
        self.assertIn('--output "$(workspaces.cache.path)/factory"', script)
        self.assertIn('--repository "$REPOSITORY"', script)
        self.assertIn('--signer-ref "$SIGNER_REF"', script)
        self.assertIn('--digest-file "$(results.FACTORY_IMAGE.path)"', script)
        self.assertIn("--image", script)
        self.assertIn("--resolve-tag", script)
        params = {p["name"]: p["default"] for p in sync_task["spec"]["params"]}
        self.assertEqual(params["REPOSITORY"], "projectbluefin/utah-packages")
        self.assertEqual(params["SIGNER_REF"], "refs/heads/main")
        self.assertEqual(params["FACTORY_IMAGE"], "")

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


class GitHubPrototypeTests(unittest.TestCase):
    """The dispatch-only kind run of the shared Task (#1691)."""

    @classmethod
    def setUpClass(cls):
        workflow = load_all(ROOT / ".github" / "workflows" / "tekton-prototype.yml")[0]
        cls.scripts = {
            step["name"]: step["run"]
            for step in workflow["jobs"]["tekton"]["steps"] if "run" in step
        }
        cls.run_script = cls.scripts["Apply task and run pipeline"]

    def wait_for(self, status: str) -> int:
        """Exit code of the wait loop when the PipelineRun stays at status."""
        script = self.run_script[self.run_script.index("RUN=$(kubectl create"):]
        with tempfile.TemporaryDirectory() as tmp:
            stubs = {
                "kubectl": 'case "$*" in *conditions*) echo "$STATUS";; *) echo pipelinerun/x;; esac',
                "sleep": "exit 0",
            }
            for name, body in stubs.items():
                stub = Path(tmp) / name
                stub.write_text(f"#!/bin/sh\n{body}\n")
                stub.chmod(0o755)
            env = {
                **os.environ, "PATH": f"{tmp}:{os.environ['PATH']}", "STATUS": status,
                "GITHUB_STEP_SUMMARY": str(Path(tmp) / "summary"), "start": "0",
            }
            return subprocess.run(
                ["bash", "-e", "-c", script], env=env, capture_output=True, text=True,
            ).returncode

    def test_only_a_finished_pipeline_run_passes(self):
        self.assertEqual(self.wait_for("True Succeeded"), 0)
        self.assertNotEqual(self.wait_for("False Failed"), 0)
        self.assertNotEqual(self.wait_for("Unknown Running"), 0)

    def test_local_registry_serves_the_tls_the_task_pushes_to(self):
        push = next(
            s["script"]
            for s in load_all(TEKTON / "tasks" / "build-rpm-package.yaml")[0]["spec"]["steps"]
            if s["name"] == "push"
        )
        self.assertIn("oras push --insecure", push)
        self.assertIn(
            "REGISTRY_HTTP_TLS_CERTIFICATE", self.scripts["Local registry + dummy auth secret"])

    def test_build_pod_leaves_cpu_for_the_control_plane(self):
        body = self.run_script.split("cat > /tmp/pipelinerun.yaml <<EOF\n", 1)[1]
        run = yaml.load(body.split("\nEOF\n", 1)[0], Loader=LOADER)
        specs = {s["pipelineTaskName"]: s for s in run["spec"]["taskRunSpecs"]}
        # ubuntu-latest has 4 CPUs.
        self.assertLess(int(specs["build-rpm"]["computeResources"]["requests"]["cpu"]), 4)


if __name__ == "__main__":
    unittest.main()
