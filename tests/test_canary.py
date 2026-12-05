#!/usr/bin/env python3
"""The canary's decisions: when it runs, and what counts as a pass."""

import contextlib
import gzip
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml

from tools import canary

ROOT = Path(__file__).resolve().parent.parent
CANARY = ROOT / ".github" / "workflows" / "canary.yml"
BUILD_STAGE = ROOT / ".github" / "workflows" / "build-stage.yml"


def job(name: str, build: str | None, restore: str | None, conclusion="success") -> dict:
    steps = []
    if restore is not None:
        steps.append({"name": canary.RESTORE_STEP, "conclusion": restore})
    if build is not None:
        steps.append({"name": canary.BUILD_STEP, "conclusion": build})
    return {"name": name, "conclusion": conclusion, "steps": steps}


SET = {"libical", "vulkan-headers", "vulkan-loader"}


def healthy_jobs() -> list[dict]:
    jobs = [
        job('pass1 / rebuild0 (["libical", "vulkan-headers"]) / build (libical)', "success", "success"),
        job('pass1 / rebuild0 (["libical", "vulkan-headers"]) / build (vulkan-headers)', "success", "success"),
        job('pass1 / rebuild4 (["vulkan-loader"]) / build (vulkan-loader)', "success", "success"),
        job("pass1 / precedence", None, None),
    ]
    for name in ("pass2", "pass3"):
        jobs += [
            job(f'{name} / rebuild0 (["libical"]) / build (libical)', "skipped", "success"),
            job(f'{name} / rebuild0 (["vulkan-headers"]) / build (vulkan-headers)', "skipped", "success"),
            job(f'{name} / rebuild4 (["vulkan-loader"]) / build (vulkan-loader)', "skipped", "success"),
        ]
    jobs.append(job(
        'pass3 / rebuild0 (["python-typing-inspection"]) / build (python-typing-inspection)',
        "success", "success",
    ))
    return jobs


class TouchesPipelineTests(unittest.TestCase):
    def test_pipeline_paths_run_the_canary(self) -> None:
        for path in (
            ".github/workflows/rebuild-rpms.yml",
            ".github/workflows/build-stage.yml",
            ".github/actions/load-buildroot/action.yml",
            "tools/publish_gate.py",
            "config/upstream-sources.json",
            "Containerfile.repo",
        ):
            with self.subTest(path=path):
                self.assertTrue(canary.touches_pipeline(["docs/x.md", path]))

    def test_recipes_and_docs_do_not(self) -> None:
        self.assertFalse(canary.touches_pipeline([
            "packages/fish/fish.spec", "docs/architecture.md", "AGENTS.md", "tests/test_x.py",
        ]))
        self.assertFalse(canary.touches_pipeline([]))


class SaltTests(unittest.TestCase):
    def test_the_salt_is_stable_and_covers_the_build_path(self) -> None:
        self.assertEqual(canary.salt(), canary.salt())
        self.assertRegex(canary.salt(), r"^canary-[0-9a-f]{16}$")
        self.assertIn(".github/workflows/build-stage.yml", canary.BUILD_PATH)
        for relative in canary.BUILD_PATH:
            self.assertTrue((ROOT / relative).is_file(), relative)

    def test_every_tool_the_build_scripts_run_is_salted(self) -> None:
        # A change to a script the build runs has to compile for real in the
        # canary. verify_hermetic_repo.py was missed (#1196's canary hit the
        # cache and never ran it).
        called = set()
        for script in ("tools/hermetic_build.sh", "tools/build_container.sh",
                       ".github/workflows/build-stage.yml"):
            text = (ROOT / script).read_text()
            for name in re.findall(r"/tools/([A-Za-z0-9_.-]+)", text):
                if (ROOT / "tools" / name).is_file():
                    called.add(f"tools/{name}")
        self.assertTrue(called)
        self.assertEqual(sorted(called - set(canary.BUILD_PATH)), [])

    def test_a_build_path_change_moves_the_salt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for relative in canary.BUILD_PATH:
                (root / relative).parent.mkdir(parents=True, exist_ok=True)
                (root / relative).write_text("x")
            before = canary.salt(root)
            (root / canary.BUILD_PATH[0]).write_text("y")
            self.assertNotEqual(before, canary.salt(root))


class LayerTests(unittest.TestCase):
    def test_two_layers_metadata_first_is_accepted(self) -> None:
        manifest = {"layers": [{"size": 10_000}, {"size": 90_000_000}]}
        self.assertEqual(canary.check_layers(manifest), [])

    def test_one_layer_is_refused(self) -> None:
        self.assertTrue(canary.check_layers({"layers": [{"size": 2_000_000_000}]}))

    def test_payload_first_is_refused(self) -> None:
        manifest = {"layers": [{"size": 90_000_000}, {"size": 10_000}]}
        self.assertTrue(canary.check_layers(manifest))

    def test_primary_sources_reads_a_gzip_primary(self) -> None:
        body = (
            '<metadata xmlns="http://linux.duke.edu/metadata/common" '
            'xmlns:rpm="http://linux.duke.edu/metadata/rpm">'
            "<package><name>libical</name><format>"
            "<rpm:sourcerpm>libical-2.5.0-1.hum1.bfin.src.rpm</rpm:sourcerpm>"
            "</format></package></metadata>"
        )
        with tempfile.TemporaryDirectory() as directory:
            repodata = Path(directory)
            (repodata / "abc-primary.xml.gz").write_bytes(gzip.compress(body.encode()))
            self.assertEqual(canary.primary_sources(repodata), {"libical"})


class CacheVerdictTests(unittest.TestCase):
    def verdict(self, jobs: list[dict]) -> list[str]:
        return canary.cache_problems(
            canary.build_outcomes(jobs), SET, "python-typing-inspection"
        )

    def test_a_healthy_canary_passes(self) -> None:
        outcomes = canary.build_outcomes(healthy_jobs())
        self.assertEqual(outcomes["pass1"]["vulkan-loader"], "compiled")
        self.assertEqual(outcomes["pass2"]["vulkan-loader"], "cache hit")
        self.assertEqual(self.verdict(healthy_jobs()), [])

    def test_a_compile_in_pass2_fails(self) -> None:
        jobs = healthy_jobs()
        for entry in jobs:
            if entry["name"].startswith("pass2") and entry["name"].endswith("(vulkan-headers)"):
                entry["steps"][1]["conclusion"] = "success"
        problems = self.verdict(jobs)
        self.assertEqual(len(problems), 1)
        self.assertIn("pass2: vulkan-headers was compiled", problems[0])

    def test_a_miss_caused_by_the_perturbation_fails(self) -> None:
        jobs = healthy_jobs()
        for entry in jobs:
            if entry["name"].startswith("pass3") and entry["name"].endswith("(libical)"):
                entry["steps"][1]["conclusion"] = "success"
        self.assertIn("pass3: libical was compiled, not a cache hit", self.verdict(jobs))

    def test_the_perturbed_package_must_compile(self) -> None:
        jobs = healthy_jobs()
        jobs[-1]["steps"][1]["conclusion"] = "skipped"
        self.assertTrue(any("must compile" in p for p in self.verdict(jobs)))

    def test_a_missing_build_is_a_failure_not_a_pass(self) -> None:
        jobs = [j for j in healthy_jobs() if not j["name"].startswith("pass2")]
        self.assertTrue(any(p.startswith("pass2 built []") for p in self.verdict(jobs)))

    def test_a_compile_in_pass2_with_buildroot_nevra_shift_passes(self) -> None:
        jobs = healthy_jobs()
        for entry in jobs:
            if entry["name"].startswith("pass2") and entry["name"].endswith("(vulkan-headers)"):
                entry["steps"][1]["conclusion"] = "success"
        locks = {
            "pass1": {
                "vulkan-headers": {
                    "buildroot": {
                        "rpms": [{"name": "gettext", "version": "0.22", "release": "4.hum1", "arch": "x86_64"}]
                    }
                }
            },
            "pass2": {
                "vulkan-headers": {
                    "buildroot": {
                        "rpms": [{"name": "gettext", "version": "0.22", "release": "4.1.hum1", "arch": "x86_64"}]
                    }
                }
            },
        }
        outcomes = canary.build_outcomes(jobs)
        problems = canary.cache_problems(
            outcomes, SET, "python-typing-inspection", locks=locks
        )
        self.assertEqual(problems, [])

    def test_a_compile_in_pass2_with_identical_buildroot_fails(self) -> None:
        jobs = healthy_jobs()
        for entry in jobs:
            if entry["name"].startswith("pass2") and entry["name"].endswith("(vulkan-headers)"):
                entry["steps"][1]["conclusion"] = "success"
        locks = {
            "pass1": {
                "vulkan-headers": {
                    "buildroot": {
                        "rpms": [{"name": "gettext", "version": "0.22", "release": "4.hum1", "arch": "x86_64"}]
                    }
                }
            },
            "pass2": {
                "vulkan-headers": {
                    "buildroot": {
                        "rpms": [{"name": "gettext", "version": "0.22", "release": "4.hum1", "arch": "x86_64"}]
                    }
                }
            },
        }
        outcomes = canary.build_outcomes(jobs)
        problems = canary.cache_problems(
            outcomes, SET, "python-typing-inspection", locks=locks
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("pass2: vulkan-headers was compiled", problems[0])

    def test_a_pure_buildroot_removal_names_the_removed_nevra(self) -> None:
        jobs = healthy_jobs()
        for entry in jobs:
            if entry["name"].startswith("pass2") and entry["name"].endswith("(vulkan-headers)"):
                entry["steps"][1]["conclusion"] = "success"
        gettext = {"name": "gettext", "version": "0.22", "release": "4.hum1", "arch": "x86_64"}
        bash = {"name": "bash", "version": "5.2", "release": "1.fc44", "arch": "x86_64"}
        locks = {
            "pass1": {"vulkan-headers": {"buildroot": {"rpms": [gettext, bash]}}},
            "pass2": {"vulkan-headers": {"buildroot": {"rpms": [gettext]}}},
        }
        tolerated: list[str] = []
        problems = canary.cache_problems(
            canary.build_outcomes(jobs), SET, "python-typing-inspection",
            locks=locks, tolerated=tolerated,
        )
        self.assertEqual(problems, [])
        self.assertEqual(tolerated, [
            "pass2: vulkan-headers recompiled due to buildroot NEVRA changes"
            " (-bash-5.2-1.fc44.x86_64)"
        ])

    def test_a_compile_in_pass2_without_a_pass2_lock_still_fails(self) -> None:
        """The lock download is continue-on-error: no pass2 lock means no tolerance."""
        jobs = healthy_jobs()
        for entry in jobs:
            if entry["name"].startswith("pass2") and entry["name"].endswith("(vulkan-headers)"):
                entry["steps"][1]["conclusion"] = "success"
        locks = {"pass1": {"vulkan-headers": {"buildroot": {"rpms": [
            {"name": "gettext", "version": "0.22", "release": "4.hum1", "arch": "x86_64"}
        ]}}}}
        tolerated: list[str] = []
        problems = canary.cache_problems(
            canary.build_outcomes(jobs), SET, "python-typing-inspection",
            locks=locks, tolerated=tolerated,
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("pass2: vulkan-headers was compiled", problems[0])
        self.assertEqual(tolerated, [])

    def test_read_pass_locks_discovers_prefixes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            p1 = root / "p1-lock-s0-libical"
            p1.mkdir(parents=True)
            (p1 / "buildroot_lock.json").write_text(json.dumps({
                "buildroot": {"rpms": [{"name": "bash", "version": "5.2", "release": "1.fc44", "arch": "x86_64"}]}
            }))
            p2 = root / "p2-lock-s0-libical"
            p2.mkdir(parents=True)
            (p2 / "buildroot_lock.json").write_text(json.dumps({
                "buildroot": {"rpms": [{"name": "bash", "version": "5.2", "release": "2.fc44", "arch": "x86_64"}]}
            }))
            locks = canary.read_pass_locks(root)
            self.assertIn("pass1", locks)
            self.assertIn("pass2", locks)
            self.assertEqual(canary.lock_nevras(locks["pass1"]["libical"]), ["bash-5.2-1.fc44.x86_64"])
            self.assertEqual(canary.lock_nevras(locks["pass2"]["libical"]), ["bash-5.2-2.fc44.x86_64"])

    def test_the_summary_names_every_outcome(self) -> None:
        outcomes = canary.build_outcomes(healthy_jobs())
        text = canary.summary(outcomes, [])
        self.assertIn("| pass2 | `vulkan-headers` | cache hit |", text)

    def test_the_summary_keeps_tolerated_compiles_next_to_failures(self) -> None:
        outcomes = canary.build_outcomes(healthy_jobs())
        text = canary.summary(outcomes, ["pass2: libical was failed, not a cache hit"], ["pass3: vulkan-headers recompiled"])
        self.assertIn("**Failed:**", text)
        self.assertIn("- pass2: libical was failed, not a cache hit", text)
        self.assertIn("**Tolerated compiles**", text)
        self.assertIn("- pass3: vulkan-headers recompiled", text)


class FlakyCheckVerdictTests(unittest.TestCase):
    JOBS = [job('pass4 / rebuild0 (["libical"]) / build (libical)', "success", "success")]
    GOOD = [
        {"title": "flaky %check retry", "message": "libical failed in %check (exit 1); retrying the build once"},
        {"title": "flaky %check", "message": "libical failed %check once and passed on retry"},
    ]

    def test_a_retried_compile_passes(self) -> None:
        self.assertEqual(canary.flaky_problems(self.JOBS, "pass4", "libical", self.GOOD), [])

    def test_a_cache_hit_proves_nothing(self) -> None:
        hit = [job('pass4 / rebuild0 (["libical"]) / build (libical)', "skipped", "success")]
        self.assertTrue(canary.flaky_problems(hit, "pass4", "libical", self.GOOD))

    def test_a_missing_retry_annotation_fails(self) -> None:
        self.assertTrue(canary.flaky_problems(self.JOBS, "pass4", "libical", self.GOOD[1:]))
        self.assertTrue(canary.flaky_problems(self.JOBS, "pass4", "libical", self.GOOD[:1]))


class StateAndIncrementalTests(unittest.TestCase):
    def test_the_state_label_must_record_the_set(self) -> None:
        label = json.dumps({"inputs": {name: "0" * 16 for name in SET}, "failed": {}})
        config = {"config": {"Labels": {"org.projectbluefin.factory.state": label}}}
        self.assertEqual(canary.check_state(config, SET), [])
        self.assertTrue(canary.check_state({"config": {"Labels": {}}}, SET))
        self.assertTrue(canary.check_state(config, SET | {"extra"}))

    def test_incremental_selection_and_waves(self) -> None:
        jobs = [
            job('pass5 / rebuild0 (["vulkan-headers"]) / build (vulkan-headers)', "success", "success"),
            job('pass5 / rebuild1 (["vulkan-loader"]) / build (vulkan-loader)', "skipped", "success"),
        ]
        expected = {"vulkan-headers": 0, "vulkan-loader": 1}
        self.assertEqual(canary.incremental_problems(
            jobs, ["vulkan-headers", "vulkan-loader"], expected, "pass5"), [])
        # libical selected too: not incremental.
        self.assertTrue(canary.incremental_problems(
            jobs, ["libical", "vulkan-headers", "vulkan-loader"], expected, "pass5"))
        # vulkan-loader at its config stage 4: waves not solved.
        staged = [dict(jobs[0]), dict(jobs[1], name='pass5 / rebuild4 (["vulkan-loader"]) / build (vulkan-loader)')]
        self.assertTrue(canary.incremental_problems(
            staged, ["vulkan-headers", "vulkan-loader"], expected, "pass5"))
        # Nothing selected at all -- what a missing state label produces.
        self.assertTrue(canary.incremental_problems([], [], expected, "pass5"))


class HermeticVerdictTests(unittest.TestCase):
    @staticmethod
    def lock(*rpms):
        return {"buildroot": {"rpms": [{"name": n, "url": u} for n, u in rpms]},
                "bootstrap": {"pull_digest": "sha256:" + "a" * 64}}

    def locks(self):
        return {
            "libical": self.lock(("gcc", "https://x/gcc.rpm")),
            "vulkan-headers": self.lock(("cmake", "https://x/cmake.rpm")),
            "vulkan-loader": self.lock(
                ("vulkan-headers", "file:///work/prior/result/noarch/vulkan-headers.rpm")),
        }

    def test_a_locked_offline_build_of_the_set_passes(self) -> None:
        outcomes = {"libical": "compiled", "vulkan-headers": "cache hit", "vulkan-loader": "compiled"}
        self.assertEqual(canary.hermetic_problems(
            outcomes, self.locks(), SET, {"vulkan-loader": "vulkan-headers"}), [])

    def test_a_stage_provider_from_the_network_is_refused(self) -> None:
        locks = self.locks()
        locks["vulkan-loader"] = self.lock(("vulkan-headers", "https://fedora/vulkan-headers.rpm"))
        outcomes = dict.fromkeys(SET, "compiled")
        self.assertTrue(canary.hermetic_problems(
            outcomes, locks, SET, {"vulkan-loader": "vulkan-headers"}))

    def test_a_missing_lock_or_bootstrap_pin_is_refused(self) -> None:
        outcomes = dict.fromkeys(SET, "compiled")
        locks = self.locks()
        del locks["libical"]
        self.assertTrue(canary.hermetic_problems(outcomes, locks, SET, {}))
        locks = self.locks()
        locks["libical"]["bootstrap"] = {}
        self.assertTrue(canary.hermetic_problems(outcomes, locks, SET, {}))

    def test_read_locks_from_downloaded_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("p6-lock-s0-vulkan-headers", "p6-lock-s1-vulkan-loader"):
                (root / name / "lock").mkdir(parents=True)
                (root / name / "lock" / "buildroot_lock.json").write_text(json.dumps({"n": name}))
            locks = canary.read_locks(root)
        self.assertEqual(sorted(locks), ["vulkan-headers", "vulkan-loader"])

    def test_a_hermetic_offline_build_counts_as_compiled(self) -> None:
        jobs = [{"name": 'pass6 / rebuild0 (["libical"]) / build (libical)', "conclusion": "success",
                 "steps": [{"name": canary.RESTORE_STEP, "conclusion": "success"},
                           {"name": canary.BUILD_STEP, "conclusion": "skipped"},
                           {"name": canary.HERMETIC_BUILD_STEP, "conclusion": "success"}]}]
        self.assertEqual(canary.build_outcomes(jobs)["pass6"]["libical"], "compiled")


class LoadJobsTests(unittest.TestCase):
    STALE = {
        "name": 'pass6 / rebuild1 (["vulkan-loader"]) / build (vulkan-loader)',
        "status": "completed", "conclusion": "success",
        "steps": [{"name": canary.RESTORE_STEP, "conclusion": "success"}],
    }
    COMPLETE = {**STALE, "steps": STALE["steps"] + [
        {"name": canary.HERMETIC_BUILD_STEP, "conclusion": "success"}]}
    ENV = {"REPOSITORY": "owner/repo", "RUN_ID": "42", "RUN_ATTEMPT": "2"}

    def test_unsettled_only_successful_completed_builds_missing_steps(self) -> None:
        self.assertEqual(canary.unsettled_build_jobs([self.STALE]), [self.STALE["name"]])
        self.assertEqual(canary.unsettled_build_jobs([self.COMPLETE]), [])
        self.assertEqual(canary.unsettled_build_jobs([{**self.STALE, "conclusion": "failure"}]), [])

    def test_reloads_and_persists_complete_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "jobs.json"
            path.write_text(json.dumps([self.STALE]))
            with mock.patch.dict(os.environ, self.ENV, clear=True), \
                    mock.patch.object(canary.time, "sleep") as sleep, \
                    mock.patch.object(canary.subprocess, "run",
                                      return_value=mock.Mock(stdout=json.dumps(self.COMPLETE) + "\n")) as run:
                self.assertEqual(canary.load_jobs(path), [self.COMPLETE])
            self.assertEqual(json.loads(path.read_text()), [self.COMPLETE])
            sleep.assert_called_once_with(30.0)
            run.assert_called_once_with(
                ["gh", "api", "--paginate",
                 "repos/owner/repo/actions/runs/42/attempts/2/jobs?per_page=100", "--jq", ".jobs[]"],
                check=True, capture_output=True, text=True)

    def test_missing_run_environment_reads_only_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "jobs.json"
            path.write_text(json.dumps([self.STALE]))
            with mock.patch.dict(os.environ, {"REPOSITORY": "owner/repo", "RUN_ATTEMPT": "2"}, clear=True), \
                    mock.patch.object(canary.subprocess, "run") as run:
                self.assertEqual(canary.load_jobs(path), [self.STALE])
            run.assert_not_called()

    def test_retry_limit_returns_stale_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "jobs.json"
            path.write_text(json.dumps([self.STALE]))
            with mock.patch.dict(os.environ, self.ENV, clear=True), \
                    mock.patch.object(canary.time, "sleep") as sleep, \
                    mock.patch.object(canary.subprocess, "run",
                                      return_value=mock.Mock(stdout=json.dumps(self.STALE))) as run:
                self.assertEqual(canary.load_jobs(path), [self.STALE])
            self.assertEqual(run.call_count, 4)
            self.assertEqual(sleep.call_count, 4)

    def test_verify_built_reloads_before_verdict(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "jobs.json"
            path.write_text(json.dumps([self.STALE]))
            with mock.patch.dict(os.environ, self.ENV, clear=True), \
                    mock.patch.object(canary.time, "sleep"), \
                    mock.patch.object(canary.subprocess, "run",
                                      return_value=mock.Mock(stdout=json.dumps(self.COMPLETE))):
                self.assertEqual(canary.main([
                    "verify-built", str(path), "--pass", "pass6", "--set", '["vulkan-loader"]',
                ]), 0)


class EarlyPublishTests(unittest.TestCase):
    def jobs(self, oci="success", early_end="2026-09-26T02:05:00Z"):
        return [
            {"name": "pass1 / publish0 / publish", "completed_at": early_end,
             "steps": [{"name": "Publish the repository as an OCI image", "conclusion": oci}]},
            {"name": "pass1 / publish / publish", "started_at": "2026-09-26T02:09:00Z", "steps": []},
        ]

    def test_an_early_image_before_the_final_one_passes(self) -> None:
        self.assertEqual(canary.early_publish_problems(self.jobs(), "pass1", 0), [])

    def test_no_image_or_a_late_one_fails(self) -> None:
        self.assertTrue(canary.early_publish_problems(self.jobs(oci="skipped"), "pass1", 0))
        self.assertTrue(canary.early_publish_problems(self.jobs(early_end="2026-09-26T02:10:00Z"), "pass1", 0))
        self.assertTrue(canary.early_publish_problems([], "pass1", 0))


class WorkflowShapeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = yaml.safe_load(CANARY.read_text())
        cls.jobs = cls.workflow["jobs"]

    def test_the_canary_set_spans_two_stages_with_a_reverse_dependency(self) -> None:
        from tools.package_inventory import source_locks

        members = json.loads(self.workflow["env"]["CANARY_SET"])
        self.assertEqual(set(members), SET)
        locks = source_locks(ROOT)
        stages = {name: locks[name].get("stage") or 0 for name in members}
        self.assertGreater(len(set(stages.values())), 1)
        spec = (ROOT / "packages" / "vulkan-loader" / "vulkan-loader.spec").read_text()
        self.assertRegex(spec, r"(?m)^BuildRequires:\s+vulkan-headers = %\{version\}$")
        self.assertLess(stages["vulkan-headers"], stages["vulkan-loader"])

    def test_the_read_only_canary_builds_the_same_set(self) -> None:
        # fork_canary.py proof accepts a canary-read-only.yml run as proof
        # for canary.yml's set, so the two must name the same packages.
        read_only = yaml.safe_load((CANARY.parent / "canary-read-only.yml").read_text())
        self.assertEqual(
            json.loads(read_only["env"]["CANARY_SET"]),
            json.loads(self.workflow["env"]["CANARY_SET"]),
        )

    def test_every_canary_source_is_on_the_lookaside(self) -> None:
        from tools.package_inventory import source_locks

        locks = source_locks(ROOT)
        members = json.loads(self.workflow["env"]["CANARY_SET"]) + ["python-typing-inspection"]
        for name in members:
            with self.subTest(name=name):
                self.assertTrue(
                    locks[name]["url"].startswith("https://src.fedoraproject.org/repo/pkgs/"),
                    "a canary must not depend on a flaky upstream host",
                )

    def test_it_runs_on_every_pull_request_and_the_gate_always_reports(self) -> None:
        triggers = self.workflow.get("on", self.workflow.get(True))
        self.assertIn("pull_request", triggers)
        self.assertIsNone(triggers["pull_request"], "paths are filtered in a job, not here")
        gate = self.jobs["canary"]
        self.assertEqual(gate["name"], "Canary")
        self.assertEqual(gate["if"], "always()")
        self.assertEqual(
            set(gate["needs"]),
            {name for name in self.jobs if name != "canary"},
        )

    def test_only_pass1_and_pass4_publish_and_passes_2_and_3_follow_pass1(self) -> None:
        self.assertNotIn("skip_publish", self.jobs["pass1"]["with"])
        self.assertNotIn("skip_publish", self.jobs["pass4"]["with"])
        for name in ("pass2", "pass3"):
            self.assertTrue(self.jobs[name]["with"]["skip_publish"])
            self.assertIn("pass1", self.jobs[name]["needs"])
        self.assertEqual(
            self.jobs["pass3"]["with"]["perturb"], '["python-typing-inspection"]'
        )

    def test_pass4_fails_one_package_on_purpose_and_is_judged_separately(self) -> None:
        pass4 = self.jobs["pass4"]["with"]
        self.assertEqual(pass4["inject_failure"], '["vulkan-loader"]')
        self.assertEqual(pass4["publish_tag"], "${{ needs.changes.outputs.tag }}")
        verify = self.jobs["verify-failure"]
        self.assertIn("always()", verify["if"])
        script = verify["steps"][-1]["run"]
        self.assertIn("\'[\"vulkan-loader\"]\'", script)
        self.assertIn('test "$DIGEST" != "$PASS1_DIGEST"', script)
        gate = next(s for s in self.jobs["canary"]["steps"] if s.get("name") == "Decide")["run"]
        self.assertIn('.key != "pass4"', gate)

    def test_pass5_is_incremental_against_pass1s_digest(self) -> None:
        pass5 = self.jobs["pass5"]
        self.assertEqual(pass5["needs"], ["changes", "pass1"])
        self.assertNotIn("full", pass5["with"])
        self.assertEqual(pass5["with"]["factory_tag"], "${{ needs.pass1.outputs.digest }}")
        self.assertEqual(pass5["with"]["perturb"], '["vulkan-headers"]')
        self.assertTrue(pass5["with"]["skip_publish"])
        spec = (ROOT / "packages" / "vulkan-loader" / "vulkan-loader.spec").read_text()
        self.assertIn("vulkan-headers", spec)

    def test_every_pass_shares_one_salt_and_its_own_artifact_prefix(self) -> None:
        passes = [n for n, j in self.jobs.items() if j.get("uses")]
        prefixes = {self.jobs[n]["with"]["artifact_prefix"] for n in passes}
        self.assertEqual(len(prefixes), len(passes))
        salts = {self.jobs[n]["with"]["cache_salt"] for n in passes}
        self.assertEqual(salts, {"${{ needs.changes.outputs.salt }}"})

    def test_verify_jobs_read_outcome_artifacts_in_both_canaries(self) -> None:
        read_only = yaml.safe_load((CANARY.parent / "canary-read-only.yml").read_text())
        expected = [
            (read_only, "verify-hermetic", "r1-outcome-*"),
            (read_only, "verify-lane", "r6-outcome-*"),
            (self.workflow, "verify-failure", "p4-outcome-*"),
            (self.workflow, "verify-hermetic", "p1-outcome-*"),
            (self.workflow, "verify-lane", "p6-outcome-*"),
            (self.workflow, "verify-cache", "p*-outcome-*"),
        ]
        for workflow, job_name, pattern in expected:
            with self.subTest(workflow=workflow["name"], job=job_name):
                steps = workflow["jobs"][job_name]["steps"]
                download = [
                    step for step in steps
                    if str(step.get("uses", "")).startswith("actions/download-artifact@")
                    and (step.get("with") or {}).get("pattern") == pattern
                ]
                self.assertEqual(len(download), 1)
                self.assertEqual(download[0]["with"]["path"], "outcomes")
                self.assertFalse(download[0].get("continue-on-error"))
                run_text = "\n".join(step.get("run", "") for step in steps)
                self.assertIn("--outcomes outcomes", run_text)


class BuildStageShapeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workflow = yaml.safe_load(BUILD_STAGE.read_text())
        cls.jobs = cls.workflow["jobs"]

    def test_plan_filters_injected_failures_before_build_matrix(self) -> None:
        self.assertIn("plan", self.jobs)
        plan_outputs = self.jobs["plan"]["outputs"]
        self.assertIn("packages", plan_outputs)
        build = self.jobs["build"]
        self.assertEqual(build.get("needs"), "plan")
        self.assertIn("needs.plan.outputs.packages != '[]'", build.get("if", ""))
        self.assertIn("needs.plan.outputs.packages", build["strategy"]["matrix"]["package"])
        self.assertNotIn("continue-on-error", build)
        for step in build["steps"]:
            self.assertNotIn("Fail this package on purpose for the canary", step.get("name", ""))

    def test_build_outcome_artifact_is_recorded_only_for_prefixed_callers(self) -> None:
        steps = self.jobs["build"]["steps"]
        by_name = {step.get("name"): step for step in steps}
        self.assertEqual(by_name[canary.BUILD_STEP].get("id"), "build_container")
        self.assertEqual(by_name[canary.HERMETIC_BUILD_STEP].get("id"), "build_hermetic")
        self.assertEqual(by_name["Build the verified source in a mock root"].get("id"), "build_mock")

        record = by_name["Record the build outcome"]
        upload = by_name["Upload the build outcome"]
        self.assertIn("inputs.artifact_prefix != ''", record["if"])
        self.assertIn("inputs.artifact_prefix != ''", upload["if"])
        self.assertEqual(
            upload["with"]["name"],
            "${{ inputs.artifact_prefix }}outcome-s${{ inputs.stage }}-${{ matrix.package }}",
        )
        self.assertEqual(upload["with"]["path"], "work/outcome/build-outcome.json")
        self.assertEqual(upload["with"]["if-no-files-found"], "error")

    def test_record_build_outcome_script_classifies_every_lane_and_miss(self) -> None:
        steps = self.jobs["build"]["steps"]
        record = next(step for step in steps if step.get("name") == "Record the build outcome")
        script = record["run"]
        cases = [
            (
                "container compile",
                {"PACKAGE": "libical", "LANE": "container", "BUILD_CONTAINER": "success",
                 "BUILD_HERMETIC": "skipped", "BUILD_MOCK": "skipped",
                 "RESTORE": "success", "CACHE_HIT": "false"},
                "compiled",
            ),
            (
                "hermetic compile",
                {"PACKAGE": "vulkan-headers", "LANE": "hermetic", "BUILD_CONTAINER": "skipped",
                 "BUILD_HERMETIC": "success", "BUILD_MOCK": "skipped",
                 "RESTORE": "success", "CACHE_HIT": "false"},
                "compiled",
            ),
            (
                "mock compile",
                {"PACKAGE": "libical", "LANE": "mock", "BUILD_CONTAINER": "skipped",
                 "BUILD_HERMETIC": "skipped", "BUILD_MOCK": "success",
                 "RESTORE": "skipped", "CACHE_HIT": ""},
                "compiled",
            ),
            (
                "hermetic cache hit",
                {"PACKAGE": "vulkan-loader", "LANE": "hermetic", "BUILD_CONTAINER": "skipped",
                 "BUILD_HERMETIC": "skipped", "BUILD_MOCK": "skipped",
                 "RESTORE": "success", "CACHE_HIT": "true"},
                "cache hit",
            ),
            (
                "container cache hit",
                {"PACKAGE": "vulkan-loader", "LANE": "container", "BUILD_CONTAINER": "skipped",
                 "BUILD_HERMETIC": "skipped", "BUILD_MOCK": "skipped",
                 "RESTORE": "success", "CACHE_HIT": "true"},
                "cache hit",
            ),
            (
                "flaky check without restore step",
                {"PACKAGE": "libical", "LANE": "hermetic", "BUILD_CONTAINER": "skipped",
                 "BUILD_HERMETIC": "success", "BUILD_MOCK": "skipped",
                 "RESTORE": "skipped", "CACHE_HIT": ""},
                "compiled",
            ),
            (
                "all build steps skipped without cache hit is unclear",
                {"PACKAGE": "libical", "LANE": "hermetic", "BUILD_CONTAINER": "skipped",
                 "BUILD_HERMETIC": "skipped", "BUILD_MOCK": "skipped",
                 "RESTORE": "success", "CACHE_HIT": "false"},
                "unclear (",
            ),
        ]
        for label, env, expected in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory:
                subprocess.run(
                    ["bash", "-c", script],
                    cwd=directory,
                    env={**os.environ, **env},
                    check=True,
                )
                payload = json.loads((Path(directory) / "work/outcome/build-outcome.json").read_text())
                self.assertEqual(payload["package"], env["PACKAGE"])
                self.assertEqual(payload["lane"], env["LANE"])
                if expected.endswith("("):
                    self.assertTrue(payload["outcome"].startswith(expected), payload)
                else:
                    self.assertEqual(payload["outcome"], expected)

    def test_filter_drops_injected_packages(self) -> None:
        import subprocess

        filter_cmd = (
            'jq -c --argjson drop "${INJECT:-[]}" '
            "'map(select(. as $p | $drop | index($p) | not))' <<<\"$PACKAGES\""
        )

        def run_filter(packages: str, inject: str) -> list[str]:
            res = subprocess.run(
                ["bash", "-euo", "pipefail", "-c", filter_cmd],
                env={"PACKAGES": packages, "INJECT": inject},
                capture_output=True,
                text=True,
                check=True,
            )
            return json.loads(res.stdout)

        self.assertEqual(
            run_filter('["libical", "vulkan-headers", "vulkan-loader"]', ""),
            ["libical", "vulkan-headers", "vulkan-loader"],
        )
        self.assertEqual(
            run_filter('["libical", "vulkan-headers", "vulkan-loader"]', '["vulkan-loader"]'),
            ["libical", "vulkan-headers"],
        )
        self.assertEqual(
            run_filter('["vulkan-loader"]', '["vulkan-loader"]'),
            [],
        )


class OutcomeArtifactTests(unittest.TestCase):
    def test_read_outcomes_and_read_pass_outcomes_handle_p_and_r_prefixes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            entries = [
                ("r1-outcome-s0-libical", {"package": "libical", "outcome": "compiled"}),
                ("r6-outcome-s1-vulkan-loader", {"package": "vulkan-loader", "outcome": "cache hit"}),
                ("p2-outcome-s0-vulkan-headers", {"package": "vulkan-headers", "outcome": "cache hit"}),
                ("p3-outcome-s0-bad", {"package": "bad"}),
            ]
            for artifact, payload in entries:
                path = root / artifact
                path.mkdir(parents=True)
                (path / "build-outcome.json").write_text(json.dumps(payload))
            self.assertEqual(
                canary.read_outcomes(root),
                {
                    "libical": "compiled",
                    "vulkan-loader": "cache hit",
                    "vulkan-headers": "cache hit",
                    "bad": "unclear (missing outcome field)",
                },
            )
            self.assertEqual(
                canary.read_pass_outcomes(root),
                {
                    "pass1": {"libical": "compiled"},
                    "pass6": {"vulkan-loader": "cache hit"},
                    "pass2": {"vulkan-headers": "cache hit"},
                    "pass3": {"bad": "unclear (missing outcome field)"},
                },
            )

    def test_recorded_outcomes_override_stale_api_steps_and_fail_closed_when_missing(self) -> None:
        stale_jobs = [
            job('pass1 / rebuild0 (["libical", "vulkan-headers"]) / build (libical)', None, None),
            job('pass1 / rebuild0 (["libical", "vulkan-headers"]) / build (vulkan-headers)', None, "success"),
            job('pass1 / rebuild1 (["vulkan-loader"]) / build (vulkan-loader)', None, None),
            job('pass6 / rebuild0 (["libical"]) / build (libical)', "success", "success"),
        ]
        outcomes = canary.build_outcomes(
            stale_jobs,
            recorded={"pass1": {"libical": "compiled", "vulkan-headers": "cache hit"}},
        )
        self.assertEqual(outcomes["pass1"]["libical"], "compiled")
        self.assertEqual(outcomes["pass1"]["vulkan-headers"], "cache hit")
        self.assertEqual(outcomes["pass1"]["vulkan-loader"], "unclear (missing outcome artifact)")
        # Passes not present in `recorded` still read from job steps.
        self.assertEqual(outcomes["pass6"]["libical"], "compiled")

    def test_failed_job_conclusion_never_becomes_compiled_via_recorded_artifact(self) -> None:
        failed_job = [job('pass1 / rebuild0 (["libical"]) / build (libical)', None, None, conclusion="failure")]
        outcomes = canary.build_outcomes(failed_job, recorded={"pass1": {"libical": "compiled"}})
        self.assertEqual(outcomes["pass1"]["libical"], "failed")


class MainTests(unittest.TestCase):
    """The command line .github/workflows/canary.yml actually gates on.

    Every step in canary.yml reads an exit status from ``canary.py``: zero is a
    pass, non-zero fails the step. The predicates above are proven directly, so
    what is left to prove is the layer between them and the workflow -- that
    each subcommand routes to its predicate with the arguments it was handed,
    that a problem list becomes exit 1 and an empty one exit 0, and that the
    operator sees the ``::error`` annotation or the step summary that explains
    the verdict. Getting any of that wrong leaves the canary green by accident.
    """

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="canary-main-")
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)

    def run_main(self, argv: list[str], stdin: str = "") -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(stdin)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = canary.main(argv)
        return code, out.getvalue(), err.getvalue()

    def jobs_file(self, jobs: list[dict], name: str = "jobs.json") -> str:
        path = self.work / name
        path.write_text(json.dumps(jobs))
        return str(path)

    # -- touches-pipeline (canary.yml:124) ---------------------------------
    #
    # The workflow branches on the status directly, so an inverted exit would
    # skip the canary on exactly the changes it exists to catch.

    def test_touches_pipeline_exits_zero_for_a_pipeline_change(self) -> None:
        code, _, _ = self.run_main(
            ["touches-pipeline"], "docs/architecture.md\ntools/publish_gate.py\n"
        )
        self.assertEqual(code, 0)

    def test_touches_pipeline_exits_one_for_recipes_and_docs(self) -> None:
        code, _, _ = self.run_main(
            ["touches-pipeline"], "packages/fish/fish.spec\ndocs/architecture.md\n"
        )
        self.assertEqual(code, 1)
        self.assertEqual(self.run_main(["touches-pipeline"], "")[0], 1)

    # -- salt (canary.yml:149) ---------------------------------------------

    def test_salt_prints_the_cache_namespace_on_stdout(self) -> None:
        code, out, _ = self.run_main(["salt"])
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), canary.salt())
        self.assertRegex(out.strip(), r"^canary-[0-9a-f]{16}$")

    # -- verify-image (canary.yml:195, :314) -------------------------------

    def test_verify_image_passes_its_arguments_through_and_reports_success(self) -> None:
        seen = {}

        def stub(image, utah_reader, expected, expect_state=False):
            seen.update(image=image, utah_reader=utah_reader, expected=expected,
                        expect_state=expect_state)
            return []

        with mock.patch.object(canary, "verify_image", stub):
            code, out, err = self.run_main([
                "verify-image", "ghcr.io/x/y@sha256:" + "a" * 64,
                "--utah-reader", "/tmp/reader.py",
                "--expect", json.dumps(sorted(SET)),
                "--expect-state",
            ])
        self.assertEqual(code, 0)
        self.assertEqual(seen["image"], "ghcr.io/x/y@sha256:" + "a" * 64)
        self.assertEqual(seen["utah_reader"], Path("/tmp/reader.py"))
        self.assertEqual(seen["expected"], SET)
        self.assertTrue(seen["expect_state"])
        self.assertIn("carries exactly the canary set", out)
        self.assertEqual(err, "")

    def test_verify_image_annotates_and_fails_on_a_problem(self) -> None:
        with mock.patch.object(canary, "verify_image", lambda *a, **k: ["one layer"]):
            code, _, err = self.run_main([
                "verify-image", "ghcr.io/x/y@sha256:" + "a" * 64,
                "--utah-reader", "/tmp/reader.py", "--expect", "[]",
            ])
        self.assertEqual(code, 1)
        self.assertIn("::error title=canary image::one layer", err)

    # -- verify-flaky (canary.yml:312) -------------------------------------

    FLAKY_JOB = 'pass4 / rebuild0 (["libical"]) / build (libical)'

    def flaky_annotations(self) -> list[dict]:
        return [
            {"title": "flaky %check retry",
             "message": "libical failed in %check (exit 1); retrying the build once"},
            {"title": "flaky %check", "message": "libical failed %check once and passed on retry"},
        ]

    def run_flaky(self, jobs: list[dict], annotations: list[dict]) -> tuple[int, str, str, mock.Mock]:
        completed = subprocess.CompletedProcess([], 0, stdout=json.dumps(annotations), stderr="")
        with mock.patch.object(canary.subprocess, "run", return_value=completed) as run, \
                mock.patch.dict(os.environ, {"REPOSITORY": "projectbluefin/utah-packages"}):
            code, out, err = self.run_main([
                "verify-flaky", self.jobs_file(jobs), "--pass", "pass4", "--package", "libical",
            ])
        return code, out, err, run

    def test_verify_flaky_reads_the_annotations_for_the_matching_job(self) -> None:
        jobs = [dict(job(self.FLAKY_JOB, "success", "success"), id=4242)]
        code, out, err, run = self.run_flaky(jobs, self.flaky_annotations())
        self.assertEqual(code, 0)
        self.assertIn("failed %check once, was retried, and built", out)
        self.assertEqual(err, "")
        self.assertIn(
            "repos/projectbluefin/utah-packages/check-runs/4242/annotations",
            run.call_args.args[0],
        )

    def test_verify_flaky_fails_without_the_retry_annotations(self) -> None:
        jobs = [dict(job(self.FLAKY_JOB, "success", "success"), id=4242)]
        code, _, err, _ = self.run_flaky(jobs, [])
        self.assertEqual(code, 1)
        self.assertIn("::error title=canary flaky check::", err)

    def test_verify_flaky_fails_without_calling_gh_when_the_job_is_absent(self) -> None:
        code, _, err, run = self.run_flaky([], self.flaky_annotations())
        self.assertEqual(code, 1)
        self.assertIn("::error title=canary flaky check::", err)
        run.assert_not_called()

    # -- verify-incremental (canary.yml:351) -------------------------------

    INCREMENTAL_JOBS = [
        job('pass5 / rebuild0 (["vulkan-headers"]) / build (vulkan-headers)', "success", "success"),
        job('pass5 / rebuild1 (["vulkan-loader"]) / build (vulkan-loader)', "skipped", "success"),
    ]
    INCREMENTAL_EXPECT = json.dumps({"vulkan-headers": 0, "vulkan-loader": 1})

    def test_verify_incremental_accepts_exactly_the_change_and_its_dependent(self) -> None:
        code, out, err = self.run_main([
            "verify-incremental", self.jobs_file(self.INCREMENTAL_JOBS),
            "--build-list", json.dumps(["vulkan-headers", "vulkan-loader"]),
            "--expect", self.INCREMENTAL_EXPECT,
        ])
        self.assertEqual(code, 0)
        self.assertIn("### Canary incremental selection", out)
        self.assertEqual(err, "")

    def test_verify_incremental_fails_when_the_selection_is_too_wide(self) -> None:
        code, _, err = self.run_main([
            "verify-incremental", self.jobs_file(self.INCREMENTAL_JOBS),
            "--build-list", json.dumps(sorted(SET)),
            "--expect", self.INCREMENTAL_EXPECT,
        ])
        self.assertEqual(code, 1)
        self.assertIn("::error title=canary incremental::", err)

    # -- verify-hermetic (canary.yml:379) ----------------------------------

    def hermetic_locks(self, staged: bool = True) -> str:
        directory = self.work / "locks"
        staged_url = "file:///work/prior/result/noarch/vulkan-headers.rpm"
        rpms = {
            "libical": ("gcc", "https://fedora/gcc.rpm"),
            "vulkan-headers": ("cmake", "https://fedora/cmake.rpm"),
            "vulkan-loader": (
                "vulkan-headers",
                staged_url if staged else "https://fedora/vulkan-headers.rpm",
            ),
        }
        for index, package in enumerate(sorted(rpms)):
            name, url = rpms[package]
            path = directory / f"p1-lock-s{index}-{package}" / "lock"
            path.mkdir(parents=True)
            (path / "buildroot_lock.json").write_text(json.dumps({
                "buildroot": {"rpms": [{"name": name, "url": url}]},
                "bootstrap": {"pull_digest": "sha256:" + "a" * 64},
            }))
        return str(directory)

    def hermetic_jobs(self) -> list[dict]:
        return [
            job(f'pass1 / rebuild0 (["{package}"]) / build ({package})', "success", "success")
            for package in sorted(SET)
        ]

    def run_hermetic(self, locks: str) -> tuple[int, str, str]:
        return self.run_main([
            "verify-hermetic", self.jobs_file(self.hermetic_jobs()),
            "--pass", "pass1", "--locks", locks, "--set", json.dumps(sorted(SET)),
            "--stage-dependency", "vulkan-loader=vulkan-headers",
        ])

    def test_verify_hermetic_accepts_locked_offline_builds(self) -> None:
        code, out, err = self.run_hermetic(self.hermetic_locks())
        self.assertEqual(code, 0)
        self.assertIn("### Canary hermetic lane", out)
        self.assertIn("- `vulkan-loader`: compiled, 1 locked packages", out)
        self.assertEqual(err, "")

    def test_verify_hermetic_fails_when_a_stage_provider_came_from_the_network(self) -> None:
        code, _, err = self.run_hermetic(self.hermetic_locks(staged=False))
        self.assertEqual(code, 1)
        self.assertIn("::error title=canary hermetic::", err)

    # -- verify-built (canary.yml:417) -------------------------------------

    def built_jobs(self, conclusion: str = "success") -> list[dict]:
        return [
            job(f'pass6 / rebuild0 (["{package}"]) / build ({package})', conclusion, "success")
            for package in sorted(SET)
        ]

    def test_verify_built_accepts_the_whole_set_and_summarises_it(self) -> None:
        code, out, err = self.run_main([
            "verify-built", self.jobs_file(self.built_jobs()),
            "--pass", "pass6", "--set", json.dumps(sorted(SET)),
        ])
        self.assertEqual(code, 0)
        self.assertIn("### Canary pass6", out)
        for package in SET:
            self.assertIn(f"- `{package}`: compiled", out)
        self.assertEqual(err, "")

    def test_verify_built_fails_when_a_package_did_not_build(self) -> None:
        code, _, err = self.run_main([
            "verify-built", self.jobs_file(self.built_jobs()[:1]),
            "--pass", "pass6", "--set", json.dumps(sorted(SET)),
        ])
        self.assertEqual(code, 1)
        self.assertIn("::error title=canary pass6::", err)

    # -- verify-early (canary.yml:220) -------------------------------------

    def early_jobs(self, oci: str = "success") -> list[dict]:
        return [
            {"name": "pass1 / publish0 / publish", "completed_at": "2026-09-26T02:05:00Z",
             "steps": [{"name": "Publish the repository as an OCI image", "conclusion": oci}]},
            {"name": "pass1 / publish / publish", "started_at": "2026-09-26T02:09:00Z",
             "steps": []},
        ]

    def test_verify_early_accepts_a_wave_published_before_the_final_image(self) -> None:
        code, out, err = self.run_main([
            "verify-early", self.jobs_file(self.early_jobs()), "--pass", "pass1", "--wave", "0",
        ])
        self.assertEqual(code, 0)
        self.assertIn("wave 0 published on its own", out)
        self.assertEqual(err, "")

    def test_verify_early_fails_when_the_wave_pushed_no_image(self) -> None:
        code, _, err = self.run_main([
            "verify-early", self.jobs_file(self.early_jobs(oci="skipped")),
            "--pass", "pass1", "--wave", "0",
        ])
        self.assertEqual(code, 1)
        self.assertIn("::error title=canary early publish::", err)

    # -- verify-cache (canary.yml:435) -------------------------------------

    def run_cache(self, jobs: list[dict]) -> tuple[int, str, str]:
        return self.run_main([
            "verify-cache", self.jobs_file(jobs),
            "--set", json.dumps(sorted(SET)), "--perturbed", "python-typing-inspection",
        ])

    def test_verify_cache_accepts_a_healthy_run_and_prints_the_step_summary(self) -> None:
        code, out, err = self.run_cache(healthy_jobs())
        self.assertEqual(code, 0)
        self.assertIn("| pass2 | `vulkan-headers` | cache hit |", out)
        self.assertIn("pass3 compiled only the perturbed package", out)
        self.assertEqual(err, "")

    def test_verify_cache_fails_when_a_cached_package_was_recompiled(self) -> None:
        jobs = healthy_jobs()
        for entry in jobs:
            if entry["name"].startswith("pass2") and entry["name"].endswith("(vulkan-headers)"):
                entry["steps"][1]["conclusion"] = "success"
        code, out, err = self.run_cache(jobs)
        self.assertEqual(code, 1)
        self.assertIn("**Failed:**", out)
        self.assertIn("::error title=canary cache::pass2: vulkan-headers was compiled", err)

    def recompile_vulkan_headers_in_pass2(self) -> list[dict]:
        jobs = healthy_jobs()
        for entry in jobs:
            if entry["name"].startswith("pass2") and entry["name"].endswith("(vulkan-headers)"):
                entry["steps"][1]["conclusion"] = "success"
        return jobs

    def write_lock(self, artifact: str, release: str) -> None:
        path = self.work / "locks" / artifact
        path.mkdir(parents=True)
        (path / "buildroot_lock.json").write_text(json.dumps({"buildroot": {"rpms": [
            {"name": "gettext", "version": "0.22", "release": release, "arch": "x86_64"}
        ]}}))

    def run_cache_with_locks(self, jobs: list[dict]) -> tuple[int, str, str]:
        return self.run_main([
            "verify-cache", self.jobs_file(jobs),
            "--set", json.dumps(sorted(SET)), "--perturbed", "python-typing-inspection",
            "--locks", str(self.work / "locks"),
        ])

    def test_verify_cache_tolerates_a_recompile_after_a_buildroot_shift(self) -> None:
        self.write_lock("p1-lock-s0-vulkan-headers", "4.hum1")
        self.write_lock("p2-lock-s0-vulkan-headers", "4.1.hum1")
        code, out, err = self.run_cache_with_locks(self.recompile_vulkan_headers_in_pass2())
        self.assertEqual(code, 0)
        self.assertIn("| pass2 | `vulkan-headers` | compiled |", out)
        self.assertIn("**Tolerated compiles**", out)
        self.assertIn("pass2: vulkan-headers recompiled due to buildroot NEVRA changes", out)
        self.assertNotIn("pass2 compiled nothing", out)
        self.assertIn("::notice title=canary cache::pass2: vulkan-headers recompiled", err)
        self.assertNotIn("::error", err)

    def test_verify_cache_fails_a_recompile_when_the_pass2_lock_is_missing(self) -> None:
        self.write_lock("p1-lock-s0-vulkan-headers", "4.hum1")
        code, out, err = self.run_cache_with_locks(self.recompile_vulkan_headers_in_pass2())
        self.assertEqual(code, 1)
        self.assertIn("**Failed:**", out)
        self.assertIn("::error title=canary cache::pass2: vulkan-headers was compiled", err)
        self.assertNotIn("::notice", err)

    def write_outcome(self, artifact: str, outcome: str) -> Path:
        root = self.work / "outcomes"
        path = root / artifact
        path.mkdir(parents=True, exist_ok=True)
        (path / "build-outcome.json").write_text(json.dumps({"outcome": outcome}))
        return root

    def test_verify_hermetic_uses_outcome_artifacts_when_api_steps_are_stale(self) -> None:
        stale_jobs = [
            job(f'pass1 / rebuild0 (["{package}"]) / build ({package})', None, None)
            for package in sorted(SET)
        ]
        for package in sorted(SET):
            self.write_outcome(f"r1-outcome-s0-{package}", "compiled")
        code, out, err = self.run_main([
            "verify-hermetic", self.jobs_file(stale_jobs),
            "--pass", "pass1", "--locks", self.hermetic_locks(),
            "--outcomes", str(self.work / "outcomes"),
            "--set", json.dumps(sorted(SET)),
            "--stage-dependency", "vulkan-loader=vulkan-headers",
        ])
        self.assertEqual(code, 0)
        self.assertIn("- `vulkan-loader`: compiled, 1 locked packages", out)
        self.assertEqual(err, "")

    def test_verify_built_uses_outcome_artifacts_and_fails_closed_when_one_is_missing(self) -> None:
        stale_jobs = [
            job(f'pass6 / rebuild0 (["{package}"]) / build ({package})', None, None)
            for package in sorted(SET)
        ]
        self.write_outcome("r6-outcome-s0-libical", "compiled")
        self.write_outcome("r6-outcome-s0-vulkan-headers", "cache hit")
        code, _, err = self.run_main([
            "verify-built", self.jobs_file(stale_jobs),
            "--pass", "pass6", "--outcomes", str(self.work / "outcomes"),
            "--set", json.dumps(sorted(SET)),
        ])
        self.assertEqual(code, 1)
        self.assertIn("missing outcome artifact", err)

        self.write_outcome("r6-outcome-s1-vulkan-loader", "compiled")
        code, out, err = self.run_main([
            "verify-built", self.jobs_file(stale_jobs),
            "--pass", "pass6", "--outcomes", str(self.work / "outcomes"),
            "--set", json.dumps(sorted(SET)),
        ])
        self.assertEqual(code, 0)
        self.assertIn("- `vulkan-loader`: compiled", out)
        self.assertEqual(err, "")

    def test_verify_cache_uses_outcome_artifacts_when_api_steps_are_stale(self) -> None:
        stale_jobs = [
            job('pass1 / rebuild0 (["libical", "vulkan-headers"]) / build (libical)', None, None),
            job('pass1 / rebuild0 (["libical", "vulkan-headers"]) / build (vulkan-headers)', None, None),
            job('pass1 / rebuild1 (["vulkan-loader"]) / build (vulkan-loader)', None, None),
            job('pass2 / rebuild0 (["libical"]) / build (libical)', None, None),
            job('pass2 / rebuild0 (["vulkan-headers"]) / build (vulkan-headers)', None, None),
            job('pass2 / rebuild1 (["vulkan-loader"]) / build (vulkan-loader)', None, None),
            job('pass3 / rebuild0 (["libical"]) / build (libical)', None, None),
            job('pass3 / rebuild0 (["vulkan-headers"]) / build (vulkan-headers)', None, None),
            job('pass3 / rebuild1 (["vulkan-loader"]) / build (vulkan-loader)', None, None),
            job('pass3 / rebuild0 (["python-typing-inspection"]) / build (python-typing-inspection)', None, None),
            # Concurrent pass6 job finished without its outcome downloaded yet.
            job('pass6 / rebuild0 (["libical"]) / build (libical)', "success", "success"),
        ]
        for package in sorted(SET):
            self.write_outcome(f"p1-outcome-s0-{package}", "compiled")
            self.write_outcome(f"p2-outcome-s0-{package}", "cache hit")
            self.write_outcome(f"p3-outcome-s0-{package}", "cache hit")
        self.write_outcome("p3-outcome-s0-python-typing-inspection", "compiled")
        code, out, err = self.run_main([
            "verify-cache", self.jobs_file(stale_jobs),
            "--set", json.dumps(sorted(SET)), "--perturbed", "python-typing-inspection",
            "--outcomes", str(self.work / "outcomes"),
        ])
        self.assertEqual(code, 0)
        self.assertIn("| pass2 | `vulkan-headers` | cache hit |", out)
        self.assertIn("| pass6 | `libical` | compiled |", out)
        self.assertEqual(err, "")

    def test_verify_flaky_uses_outcome_artifacts_when_api_steps_are_stale(self) -> None:
        stale_jobs = [dict(job(self.FLAKY_JOB, None, None), id=4242)]
        self.write_outcome("p4-outcome-s0-libical", "compiled")
        completed = subprocess.CompletedProcess([], 0, stdout=json.dumps(self.flaky_annotations()), stderr="")
        with mock.patch.object(canary.subprocess, "run", return_value=completed), \
                mock.patch.dict(os.environ, {"REPOSITORY": "projectbluefin/utah-packages"}):
            code, out, err = self.run_main([
                "verify-flaky", self.jobs_file(stale_jobs),
                "--pass", "pass4", "--package", "libical",
                "--outcomes", str(self.work / "outcomes"),
            ])
        self.assertEqual(code, 0)
        self.assertIn("failed %check once, was retried, and built", out)
        self.assertEqual(err, "")

    # -- the subcommand set itself -----------------------------------------

    def test_every_subcommand_the_workflow_invokes_is_dispatched(self) -> None:
        """A rename in canary.py that canary.yml did not follow fails here."""
        invoked = set(re.findall(
            r"(?<!\w)canary\.py\s+([a-z-]+)", (ROOT / ".github" / "workflows" / "canary.yml").read_text()
        ))
        self.assertTrue(invoked)
        for command in sorted(invoked):
            with self.subTest(command=command):
                with self.assertRaises(SystemExit) as raised:
                    self.run_main([command, "--help"])
                self.assertEqual(raised.exception.code, 0)

    def test_an_unknown_subcommand_is_refused(self) -> None:
        with self.assertRaises(SystemExit) as raised:
            self.run_main(["verify-everything"])
        self.assertNotEqual(raised.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
