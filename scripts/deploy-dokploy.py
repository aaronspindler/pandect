"""Deploy one tested GHCR image to Dokploy's worker and web applications."""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

WORKER_STOP_GRACE_SECONDS = 15 * 60
CELERY_BASELINE = "domain-apps-v1-celery"
CI_STATIC_JOBS = {"Classify changes and validate source", "CI status"}
CI_APPLICATION_JOBS = CI_STATIC_JOBS | {
    "Test and validate (amd64)",
    "Test and validate (arm64)",
    "Investigator journeys (chromium)",
    "Investigator journeys (webkit)",
    "Locked Python dependency audit",
}
CI_FULL_JOBS = CI_APPLICATION_JOBS | {"Compose smoke (amd64)", "Compose smoke (arm64)"}
CI_RELEASE = "Require successful application and Compose smoke checks"
CI_NO_ROLLOUT = "Require successful checks without a production rollout"
CI_DOCS_ONLY = "Require deliberate documentation-only skips"


class DeploymentError(Exception):
    pass


class TransientReadError(DeploymentError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def required(name):
    value = os.environ.get(name, "")
    if not value:
        raise DeploymentError(f"Set {name} in the workflow environment.")
    return value


def runner_file(name):
    path = os.path.realpath(required(name))
    root = os.path.realpath(required("RUNNER_TEMP"))
    if not path.startswith(root + os.sep):
        raise DeploymentError(f"{name} must stay inside RUNNER_TEMP.")
    return path


def github_base():
    if required("GITHUB_API_URL").rstrip("/") != "https://api.github.com":
        raise DeploymentError("Only the public GitHub API is supported.")
    repository = required("GITHUB_REPOSITORY")
    if not re.fullmatch(
        r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}", repository
    ):
        raise DeploymentError("Invalid GitHub repository identity.")
    return f"https://api.github.com/repos/{quote(repository, safe='/')}"


def release_version():
    version = required("PANDECT_VERSION")
    if not re.fullmatch(r"v(0|[1-9][0-9]{0,19})\.(0|[1-9][0-9]{0,19})", version):
        raise DeploymentError("Invalid deployment version; expected vN.N.")
    return version


def api(url, headers=None, data=None):
    request = Request(
        url,
        data=json.dumps(data).encode() if data is not None else None,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "pandect-cd/1.0",
            **(headers or {}),
        },
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=30) as response:
            body = response.read(2 * 1024 * 1024 + 1)
        if len(body) > 2 * 1024 * 1024:
            raise DeploymentError("Deployment API response exceeded its size limit.")
        return json.loads(body) if body else None
    except HTTPError as error:
        status = error.code
        error.close()
        failure = (
            TransientReadError
            if data is None and status in {408, 429, 500, 502, 503, 504}
            else DeploymentError
        )
        raise failure(f"Deployment API request failed (HTTP {status}).") from None
    # The CD runner uses Python 3.12 rather than the application's runtime.
    except (OSError, HTTPException):  # noqa: UP039  # fmt: skip
        failure = TransientReadError if data is None else DeploymentError
        raise failure(
            "Deployment API request failed; inspect service status."
        ) from None
    except ValueError:
        raise DeploymentError(
            "Deployment API returned an unexpected response."
        ) from None


def preflight():
    """Check the triggering CI attempt without accessing production credentials."""
    sha = required("TESTED_SHA")
    repository = required("GITHUB_REPOSITORY")
    run_id = required("CI_RUN_ID")
    attempt = required("CI_RUN_ATTEMPT")
    if (
        not re.fullmatch(r"[0-9a-f]{40}", sha)
        or not re.fullmatch(r"[1-9][0-9]{0,19}", run_id)
        or not re.fullmatch(r"[1-9][0-9]{0,19}", attempt)
    ):
        raise DeploymentError("Invalid CI run identity.")
    output_path = runner_file("GITHUB_OUTPUT")
    attempt = int(attempt)
    base = f"{github_base()}/actions/runs/{run_id}"
    headers = {"Authorization": f"Bearer {required('GITHUB_TOKEN')}"}
    run = api(f"{base}/attempts/{attempt}", headers)
    if (
        not isinstance(run, dict)
        or run.get("id") != int(run_id)
        or run.get("run_attempt") != attempt
        or type(run.get("run_number")) is not int
        or run["run_number"] <= 0
        or run.get("name") != "CI"
        or str(run.get("path", "")).split("@", 1)[0] != ".github/workflows/ci.yml"
        or run.get("head_sha") != sha
        or run.get("head_branch") != "main"
        or run.get("event") != "push"
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
        or not isinstance(run.get("head_repository"), dict)
        or run["head_repository"].get("full_name") != repository
    ):
        raise DeploymentError("The triggering run is not trusted successful main CI.")

    # Partial reruns may reuse a successful job from an earlier attempt. Inspect
    # exact attempts so a later rerun cannot change this event's decision.
    markers = {
        # Older CI runs already performed smoke in the two native test jobs.
        "Require successful application checks": CI_APPLICATION_JOBS,
        CI_RELEASE: CI_FULL_JOBS,
        CI_NO_ROLLOUT: CI_FULL_JOBS,
        CI_DOCS_ONLY: CI_STATIC_JOBS,
    }
    jobs = {}
    required_names = None
    decision = None
    for number in range(attempt, max(0, attempt - 20), -1):
        payload = api(f"{base}/attempts/{number}/jobs?per_page=100", headers)
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("jobs"), list)
            or not all(isinstance(job, dict) for job in payload["jobs"])
            or payload.get("total_count") != len(payload["jobs"])
            or len(payload["jobs"]) > 100
        ):
            raise DeploymentError("The CI job list is incomplete or invalid.")
        for name in CI_FULL_JOBS - jobs.keys():
            matches = [job for job in payload["jobs"] if job.get("name") == name]
            if len(matches) > 1:
                raise DeploymentError("A required CI job is ambiguous.")
            if matches:
                jobs[name] = matches[0]
        if required_names is None and "CI status" in jobs:
            steps = jobs["CI status"].get("steps")
            if not isinstance(steps, list) or not all(
                isinstance(step, dict) for step in steps
            ):
                raise DeploymentError("CI did not report its validation decision.")
            decisions = [step for step in steps if step.get("name") in markers]
            if (
                len(decisions) != 1
                or decisions[0].get("status") != "completed"
                or decisions[0].get("conclusion") != "success"
            ):
                raise DeploymentError("CI did not confirm its validation decision.")
            decision = decisions[0]["name"]
            required_names = markers[decision]
        if required_names is not None and required_names <= jobs.keys():
            break
    if (
        required_names is None
        or not required_names <= jobs.keys()
        or any(
            jobs[name].get("run_id") != int(run_id)
            or jobs[name].get("head_sha") != sha
            or jobs[name].get("status") != "completed"
            or jobs[name].get("conclusion") != "success"
            for name in required_names
        )
    ):
        raise DeploymentError("CI did not report all completed required checks.")
    eligible = decision not in {CI_DOCS_ONLY, CI_NO_ROLLOUT} and eligible_release(sha)
    with open(output_path, "a", encoding="utf-8") as output:
        output.write(f"deploy={'true' if eligible else 'false'}\nsource={sha}\n")
    if eligible:
        message = (
            "CI checks passed; production publication and deployment are eligible."
        )
    else:
        reason = {
            CI_DOCS_ONLY: "CI explicitly skipped application checks.",
            CI_NO_ROLLOUT: "the Django runtime image inputs did not change.",
        }.get(decision, "history has advanced.")
        message = "Skipped production deployment and release: " + reason
    print(message)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(runner_file("GITHUB_STEP_SUMMARY"), "a", encoding="utf-8") as summary:
            summary.write(message + "\n")


def eligible_release(sha):
    """Accept only forward commits on the current main history."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise DeploymentError("Invalid CI commit identity.")
    base = github_base()
    headers = {"Authorization": f"Bearer {required('GITHUB_TOKEN')}"}
    comparison = api(f"{base}/compare/{sha}...main", headers)
    if not isinstance(comparison, dict) or comparison.get("status") not in {
        "ahead",
        "identical",
        "behind",
        "diverged",
    }:
        raise DeploymentError("GitHub did not confirm the main commit history.")
    if comparison["status"] not in {"ahead", "identical"}:
        print("Skipped CI commit outside current main history.")
        return False
    record = latest_rollout(base, headers)
    if not record:
        return True
    previous_sha = record["sha"]
    if previous_sha != sha:
        comparison = api(f"{base}/compare/{previous_sha}...{sha}", headers)
        if not isinstance(comparison, dict) or comparison.get("status") not in {
            "ahead",
            "identical",
            "behind",
            "diverged",
        }:
            raise DeploymentError("GitHub did not confirm the rollout commit history.")
        if comparison["status"] not in {"ahead", "identical"}:
            print(
                "Skipped CI commit that does not follow the latest production attempt."
            )
            return False
    return True


def dokploy_origin():
    value = required("DOKPLOY_URL").rstrip("/")
    if not re.fullmatch(r"https://[A-Za-z0-9.:\[\]-]{1,260}", value):
        raise DeploymentError("DOKPLOY_URL must be an HTTPS origin.")
    origin = urlsplit(value)
    if not origin.hostname or origin.username or origin.password or origin.path:
        raise DeploymentError("DOKPLOY_URL must be an HTTPS origin.")
    return value


def dokploy(path, data=None, **query):
    url = f"{dokploy_origin()}/api/{path}"
    if query:
        url += "?" + urlencode(query)
    return api(url, {"x-api-key": required("DOKPLOY_API_KEY")}, data)


def run_number(name):
    value = required(name)
    if not re.fullmatch(r"[1-9][0-9]{0,19}", value):
        raise DeploymentError(f"Invalid run number in {name}.")
    return value


def rollout_log_url():
    origin = urlsplit(required("GITHUB_SERVER_URL"))
    run_id = run_number("GITHUB_RUN_ID")
    attempt = run_number("GITHUB_RUN_ATTEMPT")
    if (
        origin.scheme != "https"
        or not origin.hostname
        or origin.username
        or origin.password
        or origin.path
        or origin.query
        or origin.fragment
    ):
        raise DeploymentError("Invalid GitHub rollout log identity.")
    return (
        f"{origin.geturl()}/{required('GITHUB_REPOSITORY')}/actions/runs/{run_id}"
        f"/attempts/{attempt}"
    )


def rollout_payload(image):
    return {
        "ci_run_id": run_number("CI_RUN_ID"),
        "ci_run_attempt": run_number("CI_RUN_ATTEMPT"),
        "cd_run_id": run_number("GITHUB_RUN_ID"),
        "cd_run_attempt": run_number("GITHUB_RUN_ATTEMPT"),
        "image": image,
        "version": release_version(),
        "schema_checked": True,
    }


def create_rollout(sha, image):
    """Record the exact image revision before changing either runtime service."""
    rollout_log_url()
    result = api(
        f"{github_base()}/deployments",
        {"Authorization": f"Bearer {required('GITHUB_TOKEN')}"},
        {
            "ref": sha,
            "task": "pandect-rollout",
            "environment": "production",
            "auto_merge": False,
            "required_contexts": [],
            "production_environment": True,
            "transient_environment": False,
            "payload": rollout_payload(image),
        },
    )
    if (
        not isinstance(result, dict)
        or type(result.get("id")) is not int
        or result["id"] <= 0
        or result.get("sha") != sha
        or result.get("ref") != sha
        or result.get("task") != "pandect-rollout"
        or result.get("environment") != "production"
    ):
        raise DeploymentError("GitHub did not confirm the exact rollout identity.")
    return result["id"]


def mark_rollout(deployment_id, state, worker_task=None):
    data = {"state": state, "auto_inactive": False, "log_url": rollout_log_url()}
    if worker_task:
        data["description"] = worker_checkpoint(worker_task)
    result = api(
        f"{github_base()}/deployments/{deployment_id}/statuses",
        {"Authorization": f"Bearer {required('GITHUB_TOKEN')}"},
        data,
    )
    if (
        not isinstance(result, dict)
        or type(result.get("id")) is not int
        or result["id"] <= 0
        or result.get("state") != state
    ):
        raise DeploymentError("GitHub did not confirm the rollout status.")


def latest_rollout(base, headers):
    response = api(
        f"{base}/deployments?environment=production&task=pandect-rollout&per_page=1",
        headers,
    )
    if response == []:
        return {}
    if (
        not isinstance(response, list)
        or len(response) != 1
        or not isinstance(response[0], dict)
    ):
        raise DeploymentError("GitHub did not return an unambiguous rollout history.")
    record = response[0]
    if (
        type(record.get("id")) is not int
        or record["id"] <= 0
        or record.get("task") != "pandect-rollout"
        or record.get("environment") != "production"
        or not isinstance(record.get("sha"), str)
        or not re.fullmatch(r"[0-9a-f]{40}", record["sha"])
        or record.get("sha") != record.get("ref")
        or not isinstance(record.get("payload"), dict)
    ):
        raise DeploymentError("The latest rollout identity is invalid.")
    return record


def previous_rollout():
    base = github_base()
    headers = {"Authorization": f"Bearer {required('GITHUB_TOKEN')}"}
    record = latest_rollout(base, headers)
    if not record:
        return {}, {}
    statuses = api(f"{base}/deployments/{record['id']}/statuses?per_page=1", headers)
    if statuses == []:
        return record, {}
    if (
        not isinstance(statuses, list)
        or len(statuses) != 1
        or not isinstance(statuses[0], dict)
    ):
        raise DeploymentError("GitHub did not confirm the latest rollout status.")
    return record, statuses[0]


def git(*args):
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, timeout=15
    ).stdout


def migration_packages(revision):
    names = {"django", "django-allauth"}
    packages = tomllib.loads(git("show", f"{revision}:uv.lock").decode())["package"]
    selected = [package for package in packages if package["name"] in names]
    if {package["name"] for package in selected} != names:
        raise ValueError("Could not determine all third-party migration packages.")
    return selected


def schema_unchanged(previous_sha, sha):
    # Inspect the exact candidate and production trees without checking out or
    # executing anything from the candidate on the credentialed runner.
    if previous_sha not in git("rev-list", "--first-parent", sha).decode().splitlines():
        return False
    paths = (
        git(
            "diff",
            "--no-ext-diff",
            "--name-only",
            "--no-renames",
            "-z",
            previous_sha,
            sha,
        )
        .decode()
        .split("\0")
    )
    if any(
        "migrations" in path.split("/")
        or path.startswith("config/settings/")
        or path in {"config/settings.py", "Dockerfile", ".python-version"}
        for path in paths
    ):
        return False
    return "uv.lock" not in paths or migration_packages(
        previous_sha
    ) == migration_packages(sha)


def confirm_schema(sha, image, record, status):
    if os.environ.get("PANDECT_PRODUCTION_MIGRATED_IMAGE") == image:
        return
    payload = record.get("payload", {})
    if (
        record.get("sha") == sha
        and payload.get("image") == image
        and (payload.get("schema_checked") is True or status.get("state") == "success")
    ):
        return
    if status.get("state") == "success":
        try:
            if schema_unchanged(record["sha"], sha):
                return
        except (OSError, subprocess.SubprocessError, KeyError, ValueError):  # noqa: UP039  # fmt: skip
            pass  # No verified comparison means manual confirmation is required.
    checkpoint = (
        f"Schema verification required for {image}. Run the private production "
        "migration check from this digest, set PANDECT_PRODUCTION_MIGRATED_IMAGE "
        "to the exact image reference, and re-run the failed deploy job. "
        "See docs/operations.md."
    )
    raise DeploymentError(checkpoint)


def worker_marker(sha):
    entrypoint = f"{sha}:scripts/docker-entrypoint-worker.sh"
    try:
        lines = git("show", entrypoint).splitlines()
        celery = git("show", f"{sha}:config/celery.py")
    except (OSError, subprocess.SubprocessError, ValueError):  # noqa: UP039  # fmt: skip
        raise DeploymentError("The tested worker entrypoint is unavailable.") from None
    if b"python manage.py migrate --check --noinput" not in lines:
        raise DeploymentError(
            "The tested worker entrypoint must check schema readiness."
        )
    if b"default,analysis container=" not in celery:
        raise DeploymentError(
            "The candidate predates container-specific Celery readiness. "
            "Build from a main commit with the current worker ready signal."
        )
    return f"PANDECT_WORKER_READY {sha} default,analysis"


def records(payload):
    if isinstance(payload, dict):
        payload = payload.get("data")
    if not isinstance(payload, list) or not all(isinstance(x, dict) for x in payload):
        raise DeploymentError("Unexpected Dokploy collection response.")
    return payload


def idle_deployments(application_id):
    deployments = records(dokploy("deployment.all", applicationId=application_id))
    if any(item["status"] in {"running", "queued"} for item in deployments):
        raise DeploymentError("Another deployment is active; wait before retrying.")
    return deployments


def application_for_role(application_id, role):
    application = dokploy("application.one", applicationId=application_id)
    if (
        not isinstance(application, dict)
        or application.get("applicationId") != application_id
        or application.get("name") != role
        or application.get("sourceType") != "docker"
        or not application.get("appName")
        or not application.get("environmentId")
    ):
        raise DeploymentError(f"Dokploy did not confirm the configured {role} role.")
    return application


def check_targets(worker_id, web_id):
    worker = application_for_role(worker_id, "worker")
    web = application_for_role(web_id, "web")
    if (
        worker["appName"] == web["appName"]
        or worker["environmentId"] != web["environmentId"]
        or worker.get("serverId") != web.get("serverId")
        or (worker.get("placementSwarm") or {}) != (web.get("placementSwarm") or {})
    ):
        raise DeploymentError(
            "Dokploy web and worker must share environment and placement."
        )
    for application_id in (worker_id, web_id):
        idle_deployments(application_id)
    return worker


def worker_checkpoint(task):
    digest = hashlib.sha256(task.encode()).hexdigest()
    return f"Verified container-ready worker task sha256:{digest}"


def resume_worker(record, status, application, sha, image):
    description = status.get("description", "")
    if (
        record.get("sha") != sha
        or status.get("state") not in {"in_progress", "failure", "success"}
        or not re.fullmatch(
            r"Verified container-ready worker task sha256:[0-9a-f]{64}",
            str(description),
        )
    ):
        return None
    expected = rollout_payload(image)
    payload = record["payload"]
    previous_attempt = payload.get("cd_run_attempt", "")
    if (
        not isinstance(previous_attempt, str)
        or not re.fullmatch(r"[1-9][0-9]{0,19}", previous_attempt)
        or int(previous_attempt) >= int(expected.pop("cd_run_attempt"))
        or any(payload.get(key) != value for key, value in expected.items())
    ):
        return None
    task = current_task(application, image)
    return task if task and worker_checkpoint(task) == description else None


def task_field(task, raw_name, mapped_name):
    return str(task.get(raw_name) or task.get(mapped_name) or "").strip()


def current_task(application, image):
    query = {"appName": application["appName"]}
    server = (
        {"serverId": application["serverId"]} if application.get("serverId") else {}
    )
    tasks = records(dokploy("docker.getServiceContainersByAppName", **query, **server))
    active = [
        task
        for task in tasks
        if task_field(task, "DesiredState", "state").lower() == "running"
    ]
    if any(
        task_field(task, "DesiredState", "state").lower() != "running"
        and task_field(task, "CurrentState", "currentState")
        .lower()
        .startswith("running")
        for task in tasks
    ):
        return None
    if len(active) != 1 or not task_field(
        active[0], "CurrentState", "currentState"
    ).lower().startswith("running"):
        return None
    task_id = task_field(active[0], "ID", "containerId")
    if not task_id:
        return None
    inspection = dokploy("docker.getConfig", containerId=task_id, **server)
    if inspection.get("Spec", {}).get("ContainerSpec", {}).get("Image") != image:
        return None
    return task_id


def public_health_ready(path):
    try:
        health = api(f"https://openpandect.com{path}")
    except TransientReadError:
        raise
    except DeploymentError:
        return False
    return isinstance(health, dict) and health.get("status") == "ok"


def worker_ready(application, task, marker, started_at):
    # Dokploy can return service-wide logs when the task runs on another node.
    # Match the container assigned to this exact Swarm task in every marker.
    server = (
        {"serverId": application["serverId"]} if application.get("serverId") else {}
    )
    inspection = dokploy("docker.getConfig", containerId=task, **server)
    container = (
        inspection.get("Status", {}).get("ContainerStatus", {}).get("ContainerID")
    )
    if not isinstance(container, str) or not re.fullmatch(r"[0-9a-f]{64}", container):
        return False
    marker = f"{marker} container={container[:12]}"
    logs = dokploy(
        "application.readLogs",
        applicationId=application["applicationId"],
        tail=1000,
        since=f"{int(time.monotonic() - started_at) + 1}s",
        search=" ".join(marker.split()[:2]),
    )
    if isinstance(logs, dict):
        logs = logs.get("logs", "")
    return isinstance(logs, str) and any(
        re.sub(
            r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?"
            r"(?:Z|[+-]\d\d:\d\d) ",
            "",
            line,
        )
        == marker
        for line in logs.splitlines()
    )


def wait_ready(
    application_id, image, sha, title, previous_ids, started_at, service, marker=None
):
    timeout = WORKER_STOP_GRACE_SECONDS + 5 * 60 if service == "worker" else 12 * 60
    deadline = time.monotonic() + timeout
    stable_task = None
    stable_since = None
    application = None
    completed = False
    marker_task = None
    marker = marker or f"PANDECT_WORKER_READY {sha} default,analysis"
    waiting_for = "the matching Dokploy deployment to finish"
    while time.monotonic() < deadline:
        try:
            if not completed:
                deployments = records(
                    dokploy("deployment.all", applicationId=application_id)
                )
                deployment = next(
                    (
                        item
                        for item in deployments
                        if item["deploymentId"] not in previous_ids
                        and item.get("title") == title
                    ),
                    None,
                )
                status = deployment["status"] if deployment else "queued"
                if status not in {"running", "queued", "done"}:
                    raise DeploymentError(
                        "Dokploy reported an unsuccessful deployment."
                    )
                if status != "done":
                    time.sleep(5)
                    continue
                completed = True
            waiting_for = "one running Swarm task on the expected image"
            if application is None:
                application = application_for_role(application_id, service)
            task = current_task(application, image)
            ready = False
            if task and service == "worker":
                waiting_for = "the worker startup marker for the expected commit"
                ready = task == marker_task or worker_ready(
                    application, task, marker, started_at
                )
                marker_task = task if ready else None
            elif task:
                for path in ("/health/", "/events/health/"):
                    waiting_for = f"public web health at {path}"
                    if not public_health_ready(path):
                        break
                else:
                    ready = True
        except TransientReadError:
            # Any unknown sample interrupts the required continuous window.
            stable_since = None
            time.sleep(5)
            continue
        if ready:
            waiting_for = "the 60-second readiness window"
            if stable_task is not None and task != stable_task:
                raise DeploymentError(
                    "The application replaced its task during readiness."
                )
            if stable_since is None:
                stable_task, stable_since = task, time.monotonic()
            elif time.monotonic() - stable_since >= 60:
                return task
        elif stable_task is not None:
            raise DeploymentError(
                "The application lost readiness during its stability check."
            )
        time.sleep(5)
    raise DeploymentError(
        f"Timed out waiting for {waiting_for}. The remote deployment may still "
        "be running; inspect it before retrying."
    )


def deploy(application_id, image, sha, service, marker=None):
    version = release_version()
    print(f"Deploying {service} to Dokploy.", flush=True)
    previous = idle_deployments(application_id)
    worker = service == "worker"
    configuration = {
        "applicationId": application_id,
        "replicas": 1,
        "command": "sh" if worker else None,
        "args": ["/app/scripts/docker-entrypoint-worker.sh"] if worker else None,
        "updateConfigSwarm": {
            "Parallelism": 1,
            "Order": "stop-first" if worker else "start-first",
        },
    }
    if worker:
        configuration["stopGracePeriodSwarm"] = WORKER_STOP_GRACE_SECONDS * 10**9
    dokploy("application.update", configuration)
    dokploy(
        "application.saveDockerProvider",
        {
            "applicationId": application_id,
            "dockerImage": image,
            "registryUrl": "ghcr.io",
            "username": required("GITHUB_REPOSITORY").split("/", 1)[0],
            "password": required("DOKPLOY_REGISTRY_PASSWORD"),
        },
    )
    title = f"Deploy {service} {version} CI {required('CI_RUN_ID')}"
    started_at = time.monotonic()
    dokploy(
        "application.deploy",
        {"applicationId": application_id, "title": title, "description": image},
    )
    task = wait_ready(
        application_id,
        image,
        sha,
        title,
        {item["deploymentId"] for item in previous},
        started_at,
        service,
        marker,
    )
    print(f"Verified {service} running {version} ({sha}) from {image}.")
    return task


def summarize_elapsed(summary_path, phase, start):
    message = f"{phase} took {time.monotonic() - start:.1f} seconds."
    print(message, flush=True)
    if summary_path is not None:
        try:
            with open(summary_path, "a", encoding="utf-8") as summary:
                summary.write(f"- {message}\n")
        except OSError:
            print("Could not append the rollout timing to the job summary.")


def main():
    release_version()
    sha = required("TESTED_SHA")
    repository = required("GITHUB_REPOSITORY")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise DeploymentError("Invalid CI commit identity.")
    if not eligible_release(sha):
        return
    output_path = runner_file("GITHUB_OUTPUT")
    summary_path = (
        runner_file("GITHUB_STEP_SUMMARY")
        if os.environ.get("GITHUB_STEP_SUMMARY")
        else None
    )
    if os.environ.get("PANDECT_PRODUCTION_DATABASE_BASELINE") != CELERY_BASELINE:
        raise DeploymentError(
            "Before the first Celery release, verify the domain-app database "
            "baseline, configure private Redis for Dokploy web and worker, and "
            "quiesce older writers and workers. Set the GitHub production environment "
            f"variable PANDECT_PRODUCTION_DATABASE_BASELINE={CELERY_BASELINE}. "
            "See docs/operations.md."
        )
    dokploy_origin()
    required("DOKPLOY_API_KEY")
    required("DOKPLOY_REGISTRY_PASSWORD")
    required("CI_RUN_ID")
    image = required("PANDECT_IMAGE")
    expected = f"ghcr.io/{repository.lower()}@sha256:"
    if not image.startswith(expected) or not re.fullmatch(
        r"[0-9a-f]{64}", image.removeprefix(expected)
    ):
        raise DeploymentError(
            "Image must identify this repository by immutable digest."
        )
    worker_id = required("DOKPLOY_WORKER_APPLICATION_ID")
    web_id = required("DOKPLOY_WEB_APPLICATION_ID")
    if worker_id == web_id:
        raise DeploymentError("Worker and web must use separate Dokploy applications.")
    record, status = previous_rollout()
    confirm_schema(sha, image, record, status)
    marker = worker_marker(sha)
    worker = check_targets(worker_id, web_id)
    worker_task = resume_worker(record, status, worker, sha, image)
    deployment_id = create_rollout(sha, image)
    mark_rollout(deployment_id, "in_progress", worker_task)
    try:
        # Publish the pending marker before the final history check so CI cannot
        # mistake an in-progress rollout for a verified documentation baseline.
        if not eligible_release(sha):
            mark_rollout(deployment_id, "inactive")
            return
        if worker_task and current_task(worker, image) != worker_task:
            worker_task = None
        if worker_task:
            print("Reusing the previously verified worker task.", flush=True)
        else:
            started_at = time.monotonic()
            try:
                worker_task = deploy(worker_id, image, sha, "worker", marker)
            finally:
                summarize_elapsed(summary_path, "Worker rollout", started_at)
            mark_rollout(deployment_id, "in_progress", worker_task)
        started_at = time.monotonic()
        try:
            deploy(web_id, image, sha, "web")
        finally:
            summarize_elapsed(summary_path, "Web rollout", started_at)
        if current_task(worker, image) != worker_task or worker_task is None:
            worker_task = None
            raise DeploymentError("The worker task changed during web activation.")
    except Exception:
        try:
            mark_rollout(deployment_id, "failure", worker_task)
        except Exception:
            print("Could not mark the failed rollout; it remains unverified.")
        raise
    # If this status write fails, leave the marker unverified and block release
    # publication even though all services may already be running the image.
    mark_rollout(deployment_id, "success", worker_task)
    with open(output_path, "a", encoding="utf-8") as output:
        output.write(
            f"deployed=true\ndeployment_id={deployment_id}\n"
            f"deployment_attempt={run_number('GITHUB_RUN_ATTEMPT')}\n"
        )


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--preflight"]:
            preflight()
        elif sys.argv[1:]:
            raise DeploymentError("Usage: deploy-dokploy.py [--preflight]")
        else:
            main()
    except (DeploymentError, KeyError, TypeError) as error:
        detail = (
            str(error)
            if isinstance(error, DeploymentError)
            else "Unexpected API response."
        )
        print(f"Deployment failed: {detail}", file=sys.stderr)
        sys.exit(1)
