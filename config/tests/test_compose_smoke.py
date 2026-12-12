import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "compose-smoke.sh"
IMAGE_ID = "sha256:" + "a" * 64

# Exercise shell orchestration without executing fixtures or contacting Docker.
DOCKER_STUB = r"""
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
entry = {"args": args}
if args and args[0] == "compose":
    override = Path(args[args.index("--file", 2) + 1])
    environment = Path(args[args.index("--env-file") + 1])
    entry.update(
        override=str(override),
        override_content=override.read_text(),
        environment=str(environment),
        environment_content=environment.read_text(),
        inherited=[
            key for key in os.environ
            if key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")
            or key.startswith(("DJANGO_", "POSTGRES_", "PANDECT_", "COMPOSE_"))
        ],
    )
with open(os.environ["SMOKE_DOCKER_LOG"], "a") as output:
    output.write(json.dumps(entry) + "\n")
if args[:2] == ["image", "inspect"]:
    if os.environ.get("SMOKE_MISSING_IMAGE"):
        sys.exit(1)
    print(os.environ.get("SMOKE_RESOLVED_IMAGE", os.environ["SMOKE_IMAGE_ID"]))
elif args[:2] == ["image", "ls"] and not os.environ.get("SMOKE_BUILD_FAILURE"):
    print(os.environ["SMOKE_IMAGE_ID"])
elif args[:2] == ["image", "rm"] and os.environ.get("SMOKE_IMAGE_REMOVE_FAILURE"):
    sys.exit(1)
elif args[:3] == ["inspect", "--format", "{{.Id}}"]:
    print("a" * 64)
elif args[:3] == ["inspect", "--format", "{{.State.Running}}"]:
    print("false" if os.environ.get("SMOKE_HOSTED_WORKER_EXITED") else "true")
elif args[0] == "inspect":
    if args[-1] == os.environ.get("SMOKE_WRONG_WORKER_IMAGE"):
        print("sha256:" + "b" * 64)
    else:
        print(os.environ.get("SMOKE_RUNNING_IMAGE", os.environ["SMOKE_IMAGE_ID"]))
elif args[0] == "logs":
    container = os.environ.get("SMOKE_READY_CONTAINER", "aaaaaaaaaaaa")
    print(f"PANDECT_WORKER_READY unknown default,analysis container={container}")
elif args[0] == "compose":
    command = args[args.index("--env-file") + 2:]
    if command[:1] == ["config"]:
        project = args[args.index("--project-name") + 1]
        print(json.dumps({
            "name": project,
            "services": {
                service: {"restart": "unless-stopped"} for service in ("db", "web")
            },
            "volumes": {
                key: {"name": project + "_" + key}
                for key in ("postgres_data", "redis_data", "app_data")
            },
        }))
    elif command[:1] == ["build"] and os.environ.get("SMOKE_BUILD_FAILURE"):
        sys.exit(17)
    elif command[:1] == ["ps"] and "--status" not in command:
        print(command[-1])
    elif command == ["exec", "-T", "web", "printenv", "APP_COMMIT_SHA"]:
        print("unknown")
    elif command[-1:] == ["/app/scripts/docker-entrypoint-worker.sh"]:
        print("synthetic-hosted-worker")
"""


class ComposeSmokeCommandTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        docker = self.directory / "docker"
        docker.write_text(f"#!{sys.executable}\n" + DOCKER_STUB)
        docker.chmod(0o700)
        self.log = self.directory / "docker-log"

    def run_smoke(self, *arguments, **overrides):
        environment = {
            **os.environ,
            "PATH": str(self.directory) + os.pathsep + os.environ["PATH"],
            "SMOKE_DOCKER_LOG": str(self.log),
            "SMOKE_IMAGE_ID": IMAGE_ID,
            "DJANGO_SECRET_KEY": "synthetic-inherited-secret",
            "POSTGRES_DB": "synthetic-inherited-database",
            "PANDECT_CELERY_BROKER_URL": "redis://synthetic-inherited-host/0",
            "PANDECT_AI_GATEWAY_TOKEN": "synthetic-inherited-token",
            "OPENAI_API_KEY": "synthetic-openai-key",
            "ANTHROPIC_API_KEY": "synthetic-anthropic-key",
            "PANDECT_FUTURE_SETTING": "synthetic-inherited-value",
            "COMPOSE_FILE": "synthetic-inherited-compose",
            "COMPOSE_DISABLE_ENV_FILE": "1",
            "COMPOSE_PROJECT_NAME": "synthetic-inherited-project",
            **overrides,
        }
        result = subprocess.run(
            ["sh", str(SCRIPT), *arguments],
            env=environment,
            capture_output=True,
            text=True,
            timeout=20,
        )
        entries = (
            [json.loads(line) for line in self.log.read_text().splitlines()]
            if self.log.exists()
            else []
        )
        return result, entries

    def compose_commands(self, entries):
        return [
            entry["args"][entry["args"].index("--env-file") + 2 :]
            for entry in entries
            if entry["args"][0] == "compose"
        ]

    def assert_isolated_and_cleaned(self, entries):
        compose = [entry for entry in entries if entry["args"][0] == "compose"]
        self.assertTrue(compose)
        for entry in compose:
            self.assertEqual(entry["inherited"], [])
            self.assertIn("POSTGRES_DB=pandect_smoke", entry["environment_content"])
            self.assertIn("POSTGRES_PORT=0", entry["environment_content"])
            self.assertIn("PANDECT_WEB_PORT=0", entry["environment_content"])
            self.assertIn("PANDECT_FLOWER_PORT=0", entry["environment_content"])
            profile = entry["args"].index("--profile")
            self.assertEqual(entry["args"][profile + 1], "monitoring")
            self.assertIn(
                "PANDECT_CELERY_BROKER_URL=redis://redis:6379/0",
                entry["environment_content"],
            )
            self.assertFalse(Path(entry["override"]).exists())
            self.assertFalse(Path(entry["environment"]).exists())
        self.assertEqual(
            self.compose_commands(entries)[-1],
            ["down", "--volumes", "--remove-orphans"],
        )

    def assert_build_resources_cleaned(self, entries, *, image_exists=True):
        project = entries[0]["args"][entries[0]["args"].index("--project-name") + 1]
        image = f"{project}-app:latest"
        self.assertEqual(
            entries[1]["args"],
            ["buildx", "create", "--driver", "docker-container", "--name", project],
        )
        self.assertEqual(
            self.compose_commands(entries)[1], ["build", "--builder", project, "web"]
        )
        cleanup = [["image", "ls", "--quiet", "--filter", f"reference={image}"]]
        if image_exists:
            cleanup.append(["image", "rm", "--", image])
        cleanup.append(["buildx", "rm", "--force", project])
        self.assertEqual([entry["args"] for entry in entries[-len(cleanup) :]], cleanup)
        self.assertEqual(
            entries[-len(cleanup) - 1]["args"][-3:], self.compose_commands(entries)[-1]
        )

    def test_exited_hosted_worker_with_wrong_marker_fails_before_queue_probes(self):
        result, entries = self.run_smoke(
            SMOKE_HOSTED_WORKER_EXITED="1", SMOKE_READY_CONTAINER="bbbbbbbbbbbb"
        )
        self.assertEqual(result.returncode, 1)
        self.assertFalse(
            any(
                command[-3:] == ["check_task_worker", "--timeout", "90"]
                for command in self.compose_commands(entries)
            )
        )
        self.assertIn(
            {"args": ["logs", "--tail", "100", "synthetic-hosted-worker"]},
            entries,
        )
        self.assert_isolated_and_cleaned(entries)
        self.assert_build_resources_cleaned(entries)

    def test_default_builds_once_and_preserves_isolation_on_restarts(self):
        result, entries = self.run_smoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        commands = self.compose_commands(entries)
        database_start = [
            "up",
            "--no-build",
            "-d",
            "--wait",
            "--wait-timeout",
            "180",
            "db",
        ]
        starts = [
            command
            for command in commands
            if command[0] == "up" and command != database_start
        ]
        migrate = [
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "web",
            "python",
            "manage.py",
            "migrate",
            "--noinput",
        ]
        build = next(command for command in commands if command[0] == "build")
        self.assertLess(commands.index(build), commands.index(database_start))
        self.assertLess(commands.index(database_start), commands.index(migrate))
        self.assertLess(commands.index(migrate), commands.index(starts[0]))
        for command in starts:
            self.assertIn("--no-build", command)
        stop = commands.index(["stop", "worker"])
        broker_stop = commands.index(["stop", "redis"], stop)
        restarts = [
            command[-1] for command in commands[broker_stop:] if command[0] == "up"
        ]
        self.assertEqual(
            restarts,
            ["web", "redis", "web", "worker"],
        )
        web_recreate, broker_restart = starts[1:3]
        self.assertIn("--force-recreate", web_recreate)
        self.assertNotIn("--no-deps", web_recreate)
        self.assertIn("--wait", web_recreate)
        self.assertEqual(starts[3][-3:], ["db", "redis", "web"])
        offline = ["ps", "--status", "running", "-q", "redis"]
        offline_check = commands.index(
            offline, commands.index(web_recreate, broker_stop)
        )
        enqueue = ["exec", "-T", "web", "python", "manage.py", "shell"]
        self.assertIn(
            enqueue,
            commands[offline_check + 1 : commands.index(broker_restart, broker_stop)],
        )
        resend = [
            "exec",
            "-T",
            "web",
            "python",
            "manage.py",
            "resend_task_deliveries",
            "--unpublished",
        ]
        self.assertLess(commands.index(broker_restart), commands.index(resend))
        self.assertLess(commands.index(resend), commands.index(starts[3]))
        worker_restart = commands.index(starts[-1], broker_stop)
        hosted_settings = [
            "-e",
            "POSTGRES_DB=pandect_hosted_worker_smoke",
            "-e",
            "PANDECT_CELERY_BROKER_URL=redis://redis:6379/1",
        ]
        hosted_start = commands.index(
            [
                "run",
                "--detach",
                "--no-deps",
                *hosted_settings,
                "worker",
                "sh",
                "/app/scripts/docker-entrypoint-worker.sh",
            ],
            worker_restart,
        )
        self.assertEqual(commands[hosted_start - 2], ["stop", "worker"])
        self.assertEqual(
            commands[hosted_start - 1],
            [
                "exec",
                "-T",
                "db",
                "createdb",
                "--username",
                "pandect_smoke",
                "--template",
                "template0",
                "pandect_hosted_worker_smoke",
            ],
        )
        self.assertIn(
            ["check_task_worker", "--queue-name", "analysis", "--timeout", "30"],
            [command[-5:] for command in commands[worker_restart:hosted_start]],
        )
        self.assertEqual(
            commands[hosted_start + 2 : -1],
            [
                ["exec", "-T", *hosted_settings, "web", "python", "manage.py", *probe]
                for probe in (
                    ["migrate", "--check", "--noinput"],
                    ["check_task_worker", "--timeout", "90"],
                    [
                        "check_task_worker",
                        "--queue-name",
                        "analysis",
                        "--timeout",
                        "30",
                    ],
                )
            ],
        )
        self.assert_isolated_and_cleaned(entries)
        self.assert_build_resources_cleaned(entries)

    def test_failed_build_removes_builder_and_skips_missing_image(self):
        result, entries = self.run_smoke(SMOKE_BUILD_FAILURE="1")
        self.assertEqual(result.returncode, 17)
        self.assertFalse(
            any(command[0] == "up" for command in self.compose_commands(entries))
        )
        self.assert_isolated_and_cleaned(entries)
        self.assert_build_resources_cleaned(entries, image_exists=False)

    def test_image_removal_failure_fails_smoke_and_still_removes_builder(self):
        result, entries = self.run_smoke(SMOKE_IMAGE_REMOVE_FAILURE="1")
        self.assertEqual(result.returncode, 1)
        self.assert_isolated_and_cleaned(entries)
        self.assert_build_resources_cleaned(entries)

    def test_all_application_services_use_the_resolved_local_image(self):
        result, entries = self.run_smoke("synthetic-local-image:tested")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            entries[0]["args"],
            [
                "image",
                "inspect",
                "--format",
                "{{.Id}}",
                "--",
                "synthetic-local-image:tested",
            ],
        )
        self.assertTrue(
            all(
                entry["args"][0] in {"compose", "inspect", "logs"}
                for entry in entries[1:]
            )
        )
        compose = [entry for entry in entries if entry["args"][0] == "compose"]
        override = compose[0]["override_content"]
        self.assertEqual(override.count("image: " + IMAGE_ID), 2)
        self.assertEqual(override.count("pull_policy: never"), 2)
        for command in self.compose_commands(entries):
            self.assertNotIn("--build", command)
            self.assertNotEqual(command[0], "build")
            if command[0] == "up":
                self.assertIn("--no-build", command)
        self.assert_isolated_and_cleaned(entries)

    def test_missing_or_invalid_local_image_cannot_start_or_build(self):
        for overrides in (
            {"SMOKE_MISSING_IMAGE": "1"},
            {"SMOKE_RESOLVED_IMAGE": "invalid-image-id"},
        ):
            with self.subTest(overrides=overrides):
                self.log.unlink(missing_ok=True)
                result, entries = self.run_smoke("missing-image", **overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(len(entries), 1)
                self.assertEqual(entries[0]["args"][:2], ["image", "inspect"])

    def test_prebuilt_identity_mismatch_fails_and_cleans_up(self):
        for overrides in (
            {"SMOKE_RUNNING_IMAGE": "sha256:" + "c" * 64},
            {"SMOKE_WRONG_WORKER_IMAGE": "worker"},
        ):
            with self.subTest(overrides=overrides):
                self.log.unlink(missing_ok=True)
                result, entries = self.run_smoke("synthetic-local-image", **overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(
                    any(
                        command[0] == "exec"
                        for command in self.compose_commands(entries)
                    )
                )
                self.assert_isolated_and_cleaned(entries)

    def test_extra_arguments_fail_before_docker(self):
        result, entries = self.run_smoke("first-image", "second-image")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(entries, [])
