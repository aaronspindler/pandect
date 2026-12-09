"""Run a pinned Sherlock catalogue in a bounded, public-network-only process."""

import json
import re
import signal
import socket
import subprocess
import sys
from collections.abc import Callable
from contextlib import contextmanager, redirect_stdout, suppress
from hashlib import sha256
from importlib.resources import files
from ipaddress import ip_address
from itertools import batched, chain
from pathlib import Path
from threading import Lock, Thread
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from sherlock_project.result import QueryStatus
from urllib3.util import connection

SHERLOCK_SCAN_TIMEOUT = 300
AUTHORIZATION_INTERVAL = 2
RESPONSE_LIMIT = 2 * 1024 * 1024
RESPONSE_TIMEOUT = 4
SITE_BATCH_SIZE = 20
SHUTDOWN_MARGIN = 30
USERNAME_PATTERN = re.compile(r"(?=[A-Za-z0-9._-]*[A-Za-z0-9])[A-Za-z0-9._-]{1,150}")
BLOCKED_HTTP_CODES = {401, 403, 407, 429, 451}


class SherlockScanError(RuntimeError):
    """A scan failed without a trustworthy result."""


def _close_probe_channel(channel):
    with suppress(OSError):
        channel.shutdown(socket.SHUT_RDWR)


@contextmanager
def _serve_probe_authorization(channel, still_authorized):
    """Check each child probe against current access in the application."""
    from django.db import connections

    def serve():
        try:
            while True:
                try:
                    request = channel.recv(1)
                except TimeoutError:
                    continue
                if request != b"?" or not still_authorized():
                    return
                channel.sendall(b"+")
        except Exception:
            # A failed check or broken channel must never authorize a probe.
            return
        finally:
            _close_probe_channel(channel)
            connections.close_all()

    channel.settimeout(AUTHORIZATION_INTERVAL)
    worker = Thread(target=serve, daemon=True)
    worker.start()
    try:
        yield
    finally:
        _close_probe_channel(channel)
        worker.join(timeout=AUTHORIZATION_INTERVAL)


def _probe_authorizer(channel):
    lock = Lock()
    channel.settimeout(AUTHORIZATION_INTERVAL)

    def authorize():
        with lock:
            try:
                channel.sendall(b"?")
                if channel.recv(1) == b"+":
                    return
            except OSError:
                pass
            # Close on timeout so another probe cannot consume a stale reply.
            _close_probe_channel(channel)
            raise SherlockScanError("Case access changed.")

    return authorize


def run_sherlock(
    username: str,
    *,
    still_authorized: Callable[[], bool],
) -> tuple[str, str, list[dict[str, str]]]:
    if not USERNAME_PATTERN.fullmatch(username):
        raise SherlockScanError("This username cannot be scanned.")
    if not still_authorized():
        raise SherlockScanError("Case access changed.")

    deadline = monotonic() + SHERLOCK_SCAN_TIMEOUT
    try:
        parent, child = socket.socketpair()
        with (
            parent,
            child,
            subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    str(Path(__file__).resolve()),
                    str(child.fileno()),
                ],
                pass_fds=(child.fileno(),),
                env={},
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                encoding="utf-8",
            ) as process,
            _serve_probe_authorization(parent, still_authorized),
        ):
            child.close()
            try:
                pending_input = username
                while True:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise SherlockScanError("The scan exceeded its time limit.")
                    try:
                        output, _ = process.communicate(
                            pending_input,
                            timeout=min(AUTHORIZATION_INTERVAL, remaining),
                        )
                        break
                    except subprocess.TimeoutExpired:
                        pending_input = None
                        if not still_authorized():
                            raise SherlockScanError("Case access changed.") from None
            finally:
                if process.poll() is None:
                    process.kill()
            if process.returncode != 0:
                raise SherlockScanError("Sherlock could not finish the scan.")
    except OSError:
        raise SherlockScanError("Sherlock could not start the scan.") from None

    try:
        version, catalogue, outcomes = json.loads(output)
    except ValueError:
        raise SherlockScanError("Sherlock returned an invalid result.") from None
    return version, catalogue, outcomes


def _public_connection(address, timeout, source_address=None, socket_options=None):
    host, port = address
    # Resolve an absolute name to avoid private DNS search suffixes. Connect
    # to the exact IP that passed validation while urllib3 retains the TLS name.
    try:
        ip_address(host)
    except ValueError:
        host = host.rstrip(".") + "."
    # A global IPv6 address can still be a deployment-specific NAT64 address.
    # Use IPv4 sockets so the checked destination is the destination we dial.
    addresses = socket.getaddrinfo(
        host, port, family=socket.AF_INET, type=socket.SOCK_STREAM
    )
    last_error = None
    for family, socktype, protocol, _, sockaddr in addresses:
        ip = ip_address(sockaddr[0])
        if (
            family != socket.AF_INET
            or ip.version != 4
            or not ip.is_global
            or ip.is_multicast
            or ip.is_reserved
        ):
            continue
        sock = socket.socket(family, socktype, protocol)
        try:
            sock.settimeout(timeout)
            for option in socket_options or ():
                sock.setsockopt(*option)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
        except OSError as error:
            sock.close()
            last_error = error
        else:
            return sock
    raise OSError("No public address was reachable.") from last_error


def _web_url(url: str) -> bool:
    if not url or len(url) > 2048:
        return False
    try:
        parts = urlsplit(url)
        expected_port = {"http": 80, "https": 443}.get(parts.scheme)
        return bool(
            expected_port
            and parts.hostname
            and "." in parts.hostname.rstrip(".")
            and parts.username is None
            and parts.port in {None, expected_port}
        )
    except ValueError:
        return False


class _BoundedAdapter(HTTPAdapter):
    def __init__(self, hosts, authorize):
        super().__init__()
        self.hosts = hosts
        self.authorize = authorize

    def send(self, request, **kwargs):
        if not _web_url(request.url) or _host_key(request.url) not in self.hosts:
            raise requests.exceptions.InvalidURL("The probe URL was rejected.")
        request.headers["Accept-Encoding"] = "identity"
        deadline = monotonic() + RESPONSE_TIMEOUT
        self.authorize()
        with super().send(request, **(kwargs | {"stream": True})) as response:
            body = bytearray()
            if request.method == "HEAD":
                response.raw.close()
            else:
                # Requests decodes content before it yields chunks to the caller.
                encoding = response.headers.get("Content-Encoding", "").strip().lower()
                if encoding not in {"", "identity"}:
                    raise requests.exceptions.RequestException(
                        "The site returned unsupported content encoding."
                    )
                for chunk in response.iter_content(16 * 1024):
                    if (
                        monotonic() >= deadline
                        or len(body) + len(chunk) > RESPONSE_LIMIT
                    ):
                        raise requests.exceptions.RequestException(
                            "The site response exceeded scan limits."
                        )
                    body.extend(chunk)
            response._content = bytes(body)
            response._content_consumed = True
            return response


def _host_key(url: str) -> str:
    return urlsplit(url).hostname.rstrip(".").removeprefix("www.")


def _outcome(site: str, status: str, profile_url: str = "") -> dict[str, str]:
    return {"site": site, "status": status, "profile_url": profile_url}


def _site_outcome(site, result, config):
    status = result["status"].status
    code = result["http_status"]
    url = result["url_user"]
    if status is QueryStatus.ILLEGAL:
        return _outcome(site, "skipped")
    if status is QueryStatus.WAF or code in BLOCKED_HTTP_CODES:
        return _outcome(site, "blocked")
    if status is QueryStatus.UNKNOWN or not isinstance(code, int) or code >= 500:
        return _outcome(site, "failed")
    if code in {404, 410}:
        return _outcome(site, "not_found")
    if status is QueryStatus.AVAILABLE:
        absent = config.get("errorCode") or ()
        absent = (absent,) if isinstance(absent, int) else absent
        error_type = config.get("errorType") or ()
        return _outcome(
            site,
            "not_found"
            if (
                code in absent
                or 200 <= code < 300
                or (300 <= code < 400 and "response_url" in error_type)
            )
            else "failed",
        )
    if 200 <= code < 300 and status is QueryStatus.CLAIMED and _web_url(url):
        return _outcome(site, "found", url)
    return _outcome(site, "failed")


def _scan(username: str, *, authorize) -> tuple[str, str, list[dict[str, str]]]:
    from sherlock_project import __version__, sherlock
    from sherlock_project.notify import QueryNotify

    manifest = files("sherlock_project").joinpath("resources", "data.json").read_bytes()
    catalogue = json.loads(manifest)
    catalogue.pop("$schema", None)
    # Upstream exclusions branch at f69300dba9efb5597ccc04072d60874b2b75c472.
    exclusions_bytes = Path(__file__).with_name("sherlock_exclusions.txt").read_bytes()
    exclusions = set(exclusions_bytes.decode().splitlines())
    outcomes = [_outcome(site, "skipped") for site in catalogue if site in exclusions]

    # Sherlock separates its detection function from the CLI. Supply a
    # guarded session in this disposable process and leave the CLI update
    # request, remote manifests, proxy settings, and report files out of the run.
    sites = (site for site in catalogue if site not in exclusions)
    deadline = monotonic() + SHERLOCK_SCAN_TIMEOUT - SHUTDOWN_MARGIN
    for batch in batched(sites, SITE_BATCH_SIZE, strict=False):
        if monotonic() >= deadline:
            outcomes.extend(_outcome(site, "failed") for site in chain(batch, sites))
            break
        # Sherlock stores request futures on these dictionaries. Give each
        # batch its own copies so the full catalogue cannot retain responses.
        site_data = {site: catalogue[site].copy() for site in batch}
        hosts = {
            _host_key(config[key].replace("{}", username))
            for config in site_data.values()
            for key in ("url", "urlMain", "urlProbe")
            if key in config
        }
        with requests.Session() as session:
            session.trust_env = False
            session.max_redirects = 3
            adapter = _BoundedAdapter(hosts, authorize)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            scoped_requests = SimpleNamespace(
                session=lambda: session,
                exceptions=requests.exceptions,
            )
            with (
                patch.object(sherlock, "requests", scoped_requests),
                patch.object(connection, "create_connection", _public_connection),
            ):
                results = sherlock.sherlock(
                    username,
                    site_data,
                    QueryNotify(),
                    timeout=RESPONSE_TIMEOUT,
                )
        outcomes.extend(
            _site_outcome(site, result, site_data[site])
            for site, result in results.items()
        )
        del results, site_data

    digest = sha256(manifest + b"\0" + exclusions_bytes).hexdigest()
    outcomes.sort(key=lambda item: item["site"].casefold())
    return __version__, digest, outcomes


if __name__ == "__main__":
    if hasattr(signal, "alarm"):
        signal.alarm(SHERLOCK_SCAN_TIMEOUT)
    handle = sys.stdin.read(151)
    if len(sys.argv) != 2 or not USERNAME_PATTERN.fullmatch(handle):
        sys.exit(1)
    with socket.socket(fileno=int(sys.argv[1])) as channel, redirect_stdout(sys.stderr):
        result = _scan(handle, authorize=_probe_authorizer(channel))
    print(json.dumps(result))
