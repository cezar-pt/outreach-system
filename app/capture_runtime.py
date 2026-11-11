"""Docker isolation and bounded JSON-line RPC. Never fall back to a host browser."""
import base64
from collections import deque
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid

from app.capture_net import Broker, CaptureBlocked, CaptureSettings, CaptureTimeout, Response

ROOT = Path(__file__).resolve().parent.parent
IMAGE = "outreach-capture:1"
PROOF = ROOT / "data" / "capture-readiness.json"
MAX_LINE = 48 * 1024 * 1024


class RuntimeUnavailable(ValueError):
    pass


def fingerprint():
    paths = ["app/capture_net.py", "app/capture_runtime.py", "app/capture.py", "app/paths.py",
             "capture-runtime/worker.py", "capture-runtime/seccomp.json", "capture-runtime/Dockerfile"]
    digest = hashlib.sha256()
    for relative in paths:
        digest.update(relative.encode())
        digest.update((ROOT / relative).read_bytes())
    return digest.hexdigest()


def child_environment():
    # No .env, email/AI/API keys, database URL, proxies or Docker host overrides.
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA"}
    return {key: value for key, value in os.environ.items() if key.upper() in allowed}


def docker_command(*args):
    binary = shutil.which("docker")
    if not binary:
        raise RuntimeUnavailable("Docker is unavailable. See 'Website capture' in SETUP_AND_USAGE.md; no external capture was started.")
    return [binary, "--context", "default", *args]


def docker_output(*args):
    try:
        result = subprocess.run(docker_command(*args), env=child_environment(), capture_output=True,
                                text=True, timeout=20, check=True)
        return result.stdout
    except (subprocess.SubprocessError, OSError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        raise RuntimeUnavailable("Docker operation failed. See 'Website capture' in SETUP_AND_USAGE.md. " + str(detail)[-4000:]) from None


def engine_diagnostics():
    """Why the application's Docker endpoint may fail while a shell succeeds (read only, a few short CLI calls).

    Every Docker call of the application uses the `default` context with a stripped environment (child_environment:
    no DOCKER_HOST, DOCKER_CONTEXT or config overrides), so it never follows an operator's shell setting. A shell may
    use Docker Desktop's own context (desktop-linux, pipe dockerDesktopLinuxEngine) while the default pipe
    (docker_engine) is not there yet, for example while Docker Desktop is still starting: then `docker info` works
    in PowerShell and the application reports the engine as unreachable until the default pipe appears."""
    info = {"context": "default", "endpoint": None, "reachable": None, "error": None, "shell_context": None,
            "shell_endpoint": None, "shell_reachable": None,
            "ignored_environment": sorted(k for k in os.environ if k.upper().startswith("DOCKER_"))}
    try:
        info["endpoint"] = docker_output("context", "inspect", "default", "--format", "{{.Endpoints.docker.Host}}").strip()
    except RuntimeUnavailable:
        pass
    try:
        docker_output("version", "--format", "{{.Server.Version}}")
        info["reachable"] = True
    except RuntimeUnavailable as exc:
        info["reachable"], info["error"] = False, str(exc)[-400:]
    binary = shutil.which("docker")
    if binary:
        env = {**child_environment(), **{k: v for k, v in os.environ.items() if k.upper() == "DOCKER_CONTEXT"}}
        try:
            shown = subprocess.run([binary, "context", "show"], env=env, capture_output=True, text=True, timeout=20,
                                   check=True).stdout.strip()
        except (subprocess.SubprocessError, OSError):
            shown = None
        if shown and shown != "default":
            info["shell_context"] = shown
            try:
                info["shell_endpoint"] = docker_output("context", "inspect", shown, "--format",
                                                       "{{.Endpoints.docker.Host}}").strip()
                subprocess.run([binary, "--context", shown, "version", "--format", "{{.Server.Version}}"],
                               env=child_environment(), capture_output=True, text=True, timeout=20, check=True)
                info["shell_reachable"] = True
            except (RuntimeUnavailable, subprocess.SubprocessError, OSError):
                info["shell_reachable"] = False if info["shell_endpoint"] else None
    return info


def image_identity():
    value = json.loads(docker_output("image", "inspect", IMAGE))[0]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", value["Id"]):
        raise RuntimeUnavailable("Unexpected Docker image identity.")
    return value["Id"]


def container_arguments(name, image):
    if not re.fullmatch(r"outreach-capture-[0-9a-f]{32}", name):
        raise ValueError("Invalid ephemeral container name.")
    return ["create", "--pull", "never", "--name", name, "-i", "--network", "none", "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges=true", "--security-opt",
            "seccomp=" + str(ROOT / "capture-runtime" / "seccomp.json"), "--pids-limit", "256",
            "--memory", "1g", "--cpus", "1", "--shm-size", "256m", "--init", "--user", "pwuser",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=268435456", image]


def inspect_isolation(value, image):
    host, config = value["HostConfig"], value["Config"]
    if (value["Image"] != image or host["NetworkMode"] != "none" or host.get("Privileged")
            or not host["ReadonlyRootfs"] or config["User"] != "pwuser" or host.get("Binds")
            or host.get("Devices") or "all" not in [cap.lower() for cap in host.get("CapDrop", [])]
            or not any(option.startswith("no-new-privileges") for option in host.get("SecurityOpt", []))
            or not any(option.startswith("seccomp=") and option != "seccomp=unconfined" for option in host.get("SecurityOpt", []))
            or host.get("PidsLimit") != 256 or host.get("Memory") != 1073741824
            or any(mount.get("Type") != "tmpfs" or mount.get("Destination") != "/tmp"
                   for mount in value.get("Mounts", []))):
        raise RuntimeUnavailable("Container isolation verification failed; stopped before browser start.")


def result_details(result):
    """Diagnostic metadata only: never dump base64 PNGs or scraped body text."""
    return {"status": result.get("status"), "error": result.get("error"),
        "pages": [{key: page.get(key) for key in
                   ("source_url", "final_url", "viewport", "status", "http_status", "error", "operation",
                    "operation_elapsed_ms", "page_elapsed_ms", "rpc_started_ms", "rpc_finished_ms", "outstanding_requests",
                    "interactions", "screenshot_phase", "original_captured_at", "observed_page_url", "overlay_review", "limitations", "text_usability", "screenshot_usability")}
                  for page in result.get("pages", [])],
        "denied": result.get("denied", []), "browser_failures": result.get("browser_failures", []),
        "navigation_events": result.get("navigation_events", []), "broker_rpc": result.get("broker_rpc", {}),
        "browser_requests": result.get("browser_requests", {}), "omitted_denials": result.get("omitted_denials", 0)}


class Renderer:
    def __init__(self, image=None, *, diagnostics_dir=None):
        self.image = image or image_identity()
        self.diagnostics_dir = Path(diagnostics_dir) if diagnostics_dir is not None else None

    def render(self, url, settings, broker, heartbeat=lambda: True):
        name = "outreach-capture-" + uuid.uuid4().hex
        proc = None
        messages = queue.Queue(maxsize=8)
        ready = False
        result = None
        stderr_chunks = deque(maxlen=32)  # At most 128 KiB; always drain to avoid deadlocks.
        stderr_thread = None
        try:
            docker_output(*container_arguments(name, self.image))
            inspect_isolation(json.loads(docker_output("inspect", name))[0], self.image)
            proc = subprocess.Popen(docker_command("start", "-a", "-i", name), env=child_environment(),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

            def read_stderr():
                while chunk := proc.stderr.read1(4096):
                    stderr_chunks.append(chunk)
            stderr_thread = threading.Thread(target=read_stderr, daemon=True)
            stderr_thread.start()

            def read_messages():
                while True:
                    line = proc.stdout.readline(MAX_LINE + 1)
                    if not line or len(line) > MAX_LINE:
                        messages.put(None)
                        return
                    messages.put(line)
            threading.Thread(target=read_messages, daemon=True).start()

            def reply(value):
                proc.stdin.write((json.dumps(value, ensure_ascii=True) + "\n").encode())
                proc.stdin.flush()
            reply({"url": url, "settings": settings.dictionary()})
            started, renewed = time.monotonic(), time.monotonic()
            while time.monotonic() - started < settings.total_seconds + 20:
                if time.monotonic() - renewed > 10:
                    if not heartbeat():
                        raise CaptureBlocked("worker_lease_lost")
                    renewed = time.monotonic()
                try:
                    line = messages.get(timeout=.25)
                except queue.Empty:
                    continue
                if line is None:
                    raise RuntimeUnavailable("Capture container stopped or exceeded its protocol limit.")
                message = json.loads(line)
                if message.get("type") == "ready":
                    expected = hashlib.sha256((ROOT / "capture-runtime" / "worker.py").read_bytes()).hexdigest()
                    if message.get("worker_sha256") != expected or message.get("isolation") != "network-none":
                        raise RuntimeUnavailable("Capture image is stale or isolation failed. Rebuild it.")
                    ready = True
                elif message.get("type") == "fatal":
                    raise RuntimeUnavailable("Capture worker failed: " + str(message.get("error", "unknown"))[:4000])
                elif not ready:
                    raise RuntimeUnavailable("Browser did not verify its network isolation.")
                elif message.get("type") == "request":
                    rpc_id = message.get("rpc_id")
                    if (type(rpc_id) is not int or not 1 <= rpc_id <= 2 * settings.max_requests
                            or message.get("viewport") not in {"desktop", "mobile"}):
                        raise RuntimeUnavailable("Invalid broker RPC identity.")
                    request_started = time.monotonic()
                    event_start, failure_start = len(broker.events), len(broker.failures)
                    def reply_response(value):
                        reply({**value, "rpc_id": rpc_id,
                               "broker_elapsed_ms": round((time.monotonic() - request_started) * 1000)})
                    try:
                        response = broker.fetch(message["url"], method=message.get("method"),
                            resource=message.get("resource"), frame=message.get("frame"), viewport=message["viewport"])
                        # Strip cookies, auth, content encoding, reporting and other transport headers.
                        headers = {key: value for key, value in response.headers.items()
                                   if key in {"content-type", "location", "content-security-policy"}}
                        reply_response({"status": response.status, "headers": headers,
                               "body": base64.b64encode(response.body).decode("ascii")})
                    except (CaptureBlocked, CaptureTimeout) as exc:
                        reply_response({"blocked": str(exc)})
                    except OSError:
                        reply_response({"blocked": "network_error"})
                    finally:
                        for event in broker.events[event_start:]:
                            event["rpc_id"] = rpc_id
                        for event in broker.failures[failure_start:]:
                            event["rpc_id"] = rpc_id
                elif message.get("type") == "result":
                    result = message
                    return result
                else:
                    raise RuntimeUnavailable("Browser could not complete capture; no unsafe fallback is available.")
            raise CaptureTimeout("container_timeout")
        finally:
            failure = sys.exc_info()[1]
            if proc:
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=10)
                stderr_thread.join(timeout=2)
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    stream.close()
            # Cleanup must still run if writing optional diagnostics fails.
            try:
                docker_output("rm", "-f", name)
            except RuntimeUnavailable:
                pass
            if self.diagnostics_dir is not None:
                self.diagnostics_dir.mkdir(parents=True, exist_ok=True)
                detail = {"image": self.image, "container": name, "isolation_ready": ready,
                    "failure": str(failure)[:4000] if failure else None,
                    "result": result_details(result) if result else None,
                    "network": {"requests": broker.events, "blocked": broker.blocked}}
                (self.diagnostics_dir / (name + ".json")).write_text(json.dumps(detail, indent=2), encoding="utf-8")
                (self.diagnostics_dir / (name + ".stderr.log")).write_bytes(b"".join(stderr_chunks))
            if result is not None:
                result["runtime_stderr"] = b"".join(stderr_chunks).decode("utf-8", errors="replace")


FIXTURE_ROOT = "https://fixtures.capture-selftest.net/"


def fixture_broker(case, settings=None):
    """Controlled in-memory responses. Never resolves DNS or opens a network socket."""
    if settings is None:
        settings = (CaptureSettings(max_pages=3, pages=EXPLICIT_FIXTURE_PAGES) if case in EXPLICIT_FIXTURE_CASES else
                    CaptureSettings(max_pages=1, max_requests={"viewport_allocation": 12, "viewport_http_allocation": 20}.get(case, 120)))

    def resolver(host, port, timeout):
        if host in {"localhost", "private.capture-selftest.net"}:
            return ["127.0.0.1"]
        return ["1.1.1.1"]  # validated placeholder, never connected

    def transport(url, address, timeout, limit):
        from urllib.parse import urlsplit
        path = urlsplit(url).path
        if path == "/robots.txt":
            if case == "serial_page_budget":
                # Exercise real broker rate enforcement, not arbitrary test
                # sleeps: 21 parser scripts exceed the old 20s navigation cap,
                # then queued images exceed the old 2s readiness allowance.
                return Response(200, {"content-type": "text/plain"}, b"User-agent: *\nCrawl-delay: 1\nDisallow:\n")
            if case in {"robots_subresource_denial", "explicit_page_subresource_denial"} \
                    and urlsplit(url).hostname == "assets.fixtures.capture-selftest.net":
                return Response(403, {"content-type": "text/plain"}, b"Controlled denial")
            return Response(404, {"content-type": "text/plain"}, b"")
        if case == "timeout":
            raise CaptureTimeout("fixture_timeout")
        if case == "public_divi_script" and path.endswith("/core/admin/js/common.js"):
            return Response(200, {"content-type": "application/javascript"},
                b"document.addEventListener('DOMContentLoaded',()=>document.querySelector('h1').textContent='Precision machining - public Divi bundle loaded');")
        if case in {"viewport_allocation", "viewport_http_allocation"} and path.endswith(".svg"):
            return Response(200, {"content-type": "image/svg+xml"},
                b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10" fill="green"/></svg>')
        if case in {"parser_asset_queue", "serial_page_budget"}:
            if path.endswith(".js"):
                return Response(200, {"content-type": "application/javascript"}, b"/* controlled parser dependency */")
            if path.endswith(".svg"):
                return Response(200, {"content-type": "image/svg+xml"},
                    b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>')
        if case == "redirect" and path == "/":
            return Response(302, {"location": "/welcome", "content-type": "text/html"}, b"")
        if case == "redirect_chain":
            if path == "/":
                return Response(302, {"location": "/middle"}, b"")
            if path == "/middle":
                return Response(307, {"location": "/public/welcome/"}, b"")
            if path == "/public/mark.svg":
                return Response(200, {"content-type": "image/svg+xml"},
                    b'<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"><rect width="20" height="20" fill="green"/></svg>')
        if case == "explicit_page_offsite_redirect" and path == "/policies/repair/":
            return Response(302, {"location": "https://other-site.capture-selftest.net/policies/repair/", "content-type": "text/html"}, b"")
        if case in EXPLICIT_FIXTURE_CASES and path in {"/we-fix-stuff/", "/policies/repair/"}:
            label = "Repair intake" if path == "/we-fix-stuff/" else "Repair policy"
            # A tracker-like image on another host that the policy refuses: the page is partial evidence and the
            # next explicit page is still captured.
            extra = ('<img src="https://assets.fixtures.capture-selftest.net/pixel.png">'
                     if case == "explicit_page_subresource_denial" and path == "/policies/repair/" else "")
            return Response(200, {"content-type": "text/html; charset=utf-8"},
                f"<title>{label} fixture</title><h1>{label}</h1><p>{label} explicit page text.</p>{extra}".encode())
        if case == "redirect_private" and path == "/":
            return Response(302, {"location": "https://private.capture-selftest.net/", "content-type": "text/html"}, b"")
        if case == "oversized":
            return Response(200, {"content-type": "text/html"}, b"x" * (settings.max_response_bytes + 1))
        if case == "cookie_wall":
            html = "<h1>Consent required</h1><p>Accept all cookies to view this website.</p>"
        else:
            html = "<title>Controlled workshop fixture</title><h1>Precision machining</h1><p>Fixture business text.</p>"
        if case == "unsafe_subrequest":
            html += '<img src="http://127.0.0.1/private"><img src="https://private.capture-selftest.net/private">'
        if case == "robots_subresource_denial":
            html += '<img src="https://assets.fixtures.capture-selftest.net/one.png"><img src="https://assets.fixtures.capture-selftest.net/two.png">'
        if case == "redirect_chain":
            html += '<img src="../mark.svg" alt="Controlled relative-path fixture">'
        if case == "parser_asset_queue":
            html += ''.join(f'<img src="/asset-{number}.svg">' for number in range(4))
            html += '<script src="/parser.js"></script>'
        if case == "serial_page_budget":
            html += ''.join(f'<img src="/asset-{number}.svg">' for number in range(5))
            html += ''.join(f'<script defer src="/parser-{number}.js"></script>' for number in range(21))
        if case in EXPLICIT_FIXTURE_CASES:
            # A discovery-keyword link that explicit capture must not follow.
            html += '<a href="/about-us/">About us</a><a href="/we-fix-stuff/">Repairs</a>'
        if case == "public_divi_script":
            html += '<script src="/wp-content/themes/Divi/core/admin/js/common.js?ver=fixture"></script>'
        if case in {"viewport_allocation", "viewport_http_allocation"}:
            # Same homepage, different desktop workload. No public URLs or sleeps.
            resource = "video" if case == "viewport_allocation" else "img"
            extension = "mp4" if resource == "video" else "svg"
            count = 24 if resource == "video" else 12
            html += ("<script>for(let i=0;i<(innerWidth>1000?" + str(count) + ":0);i++){let e=document.createElement('" + resource + "');"
                     "e.src='/asset-'+i+'-desktop." + extension + "';document.body.appendChild(e);}</script>")
            html += '<img src="/mobile-mark.svg" alt="allocation fixture">'
        if case in {"promotion_dismissal", "overlay_consent", "overlay_ambiguous"}:
            label = "Accept all cookies; consent required" if case == "overlay_consent" else "Special offer promotion"
            button_label = "No thanks" if case == "overlay_ambiguous" else "Close promotion"
            html += ('<div class="pum pum-active" role="dialog" id="fixture-promotion" style="position:fixed;inset:0;background:#123e;z-index:999;color:white">'
                '<h2>' + label + '</h2><button type="button" class="pum-close" aria-label="' + button_label + '" '
                'onclick="this.closest(\'.pum\').remove()">' + button_label + '</button></div>')
        return Response(200, {"content-type": "text/html; charset=utf-8"}, html.encode())
    broker = Broker(FIXTURE_ROOT, settings, resolver=resolver, transport=transport)
    return broker


EXPLICIT_FIXTURE_PAGES = (FIXTURE_ROOT + "policies/repair/", FIXTURE_ROOT + "we-fix-stuff/")
EXPLICIT_FIXTURE_CASES = {"explicit_pages", "explicit_page_offsite_redirect", "explicit_page_subresource_denial"}
FIXTURE_EXPECTATIONS = {"success": "success", "redirect": "success", "timeout": "timeout",
    "redirect_private": "blocked", "unsafe_subrequest": "blocked", "oversized": "blocked", "cookie_wall": "cookie_wall",
    "redirect_chain": "success", "robots_subresource_denial": "blocked", "parser_asset_queue": "success",
    "serial_page_budget": "success", "public_divi_script": "success",
    "viewport_allocation": "blocked", "viewport_http_allocation": "blocked",
    "promotion_dismissal": "success", "overlay_consent": "cookie_wall", "overlay_ambiguous": "blocked",
    "explicit_pages": "success", "explicit_page_offsite_redirect": "blocked",
    "explicit_page_subresource_denial": "blocked"}
FIXTURE_FINAL_URLS = {"redirect": FIXTURE_ROOT + "welcome", "redirect_chain": FIXTURE_ROOT + "public/welcome/"}


def verify_explicit_fixture(case, result, broker):
    """Explicit pages replace the homepage and discovery; an explicit page cannot redirect off the lead's site."""
    if case not in EXPLICIT_FIXTURE_CASES:
        return
    pages = {(p["source_url"], p["viewport"]): p for p in result["pages"]}
    requested = {event["url"] for event in broker.events}
    # Pages are visited in sorted order. A blocked page ends that viewport's capture (never work around a block),
    # so after the blocked policy page the intake page is correctly not attempted.
    # A page whose only refusals were subresources (explicit_page_subresource_denial) is partial evidence and does
    # not end the viewport.
    expected = (set(EXPLICIT_FIXTURE_PAGES) if case in {"explicit_pages", "explicit_page_subresource_denial"}
                else {FIXTURE_ROOT + "policies/repair/"})
    assets = "https://assets.fixtures.capture-selftest.net/"
    if (set(pages) != {(url, view) for url in expected for view in ("desktop", "mobile")}
            or FIXTURE_ROOT in requested or FIXTURE_ROOT + "about-us/" in requested
            or any(not event["url"].startswith(FIXTURE_ROOT) and not (
                case == "explicit_page_subresource_denial" and event["url"].startswith(assets))
                   for event in broker.events)):
        raise RuntimeUnavailable("Explicit-page fixture captured the wrong pages: " + json.dumps(sorted(pages)))
    repair = [pages[(FIXTURE_ROOT + "policies/repair/", view)] for view in ("desktop", "mobile")]
    if case == "explicit_pages" and any(
            p["status"] != "success" or p["final_url"] != p["source_url"] or text not in p["visible_text"]
            for url, text in ((FIXTURE_ROOT + "we-fix-stuff/", "Repair intake explicit page text."),
                              (FIXTURE_ROOT + "policies/repair/", "Repair policy explicit page text."))
            for p in (pages[(url, view)] for view in ("desktop", "mobile"))):
        raise RuntimeUnavailable("Explicit page evidence missing.")
    if case == "explicit_page_offsite_redirect" and any(p["status"] != "blocked" or p["visible_text"] for p in repair):
        raise RuntimeUnavailable("An explicit page followed a redirect off the lead's site.")
    if case == "explicit_page_subresource_denial":
        intake = [pages[(FIXTURE_ROOT + "we-fix-stuff/", view)] for view in ("desktop", "mobile")]
        if (any(p["status"] != "blocked" or p.get("error") != "subresources_denied"
                or "Repair policy explicit page text." not in p["visible_text"] or not p.get("screenshot") for p in repair)
                or any(p["status"] != "success" or "Repair intake explicit page text." not in p["visible_text"]
                       for p in intake)):
            raise RuntimeUnavailable("A refused subresource must leave partial evidence and not stop the next page: "
                                     + json.dumps([(p["source_url"], p["viewport"], p["status"], p.get("error"))
                                                   for p in repair + intake]))


def verify_fidelity_fixture(case, result, broker):
    """Doctor must check evidence/interaction contracts, not just aggregate status."""
    if case not in {"public_divi_script", "viewport_allocation", "viewport_http_allocation",
                    "promotion_dismissal", "overlay_consent", "overlay_ambiguous"}:
        return
    pages = {p["viewport"]: p for p in result["pages"]}
    valid = (set(pages) == {"desktop", "mobile"} and
             all(p["screenshot"] and p["original_screenshot"] and p["visible_text"]
                 and p["operation"] == "complete" and not p["outstanding_requests"] for p in pages.values()))
    if case == "public_divi_script":
        valid = valid and all("public Divi bundle loaded" in p["visible_text"] for p in pages.values()) and not result["denied"]
    elif case in {"viewport_allocation", "viewport_http_allocation"}:
        expected = "viewport_browser_request_limit" if case == "viewport_allocation" else "viewport_http_request_limit"
        valid = (valid and any(d["reason"] == expected and d["viewport"] == "desktop" for d in result["denied"])
                 and not any(d["viewport"] == "mobile" for d in result["denied"])
                 and pages["mobile"]["status"] == "success" and broker.requests <= broker.settings.max_requests
                 and all(n <= broker.settings.max_requests // 2 for n in broker.viewport_requests.values()))
    elif case == "promotion_dismissal":
        valid = valid and all(p["interactions"][0].get("outcome") == "dismissed"
            and p["original_screenshot"] != p["screenshot"] and "Special offer" in p["original_visible_text"]
            and "Special offer" not in p["visible_text"] and p["screenshot_phase"] == "after_promotion_dismissal"
            for p in pages.values())
    else:
        valid = valid and all(p["interactions"][0]["decision"] == "review"
            and not p["interactions"][0].get("outcome") and p["screenshot"] == p["original_screenshot"]
            for p in pages.values())
    if not valid:
        raise RuntimeUnavailable("Fidelity fixture contract failed: " + case + "; " + json.dumps(result_details(result)))


def verify_runtime():
    if PROOF.is_file():
        # A failed recheck must revoke the previous pass, while preserving its
        # audit record. Never leave an older pass active after a failed recheck.
        archived = PROOF.with_name("capture-readiness-previous-" + uuid.uuid4().hex + ".json")
        if archived.exists():
            raise RuntimeUnavailable("Readiness archive name collision; verification stopped.")
        PROOF.rename(archived)
    renderer = Renderer(diagnostics_dir=ROOT / "data" / "capture-fixtures" / uuid.uuid4().hex / "diagnostics")
    results = {}
    for case, expected in FIXTURE_EXPECTATIONS.items():
        broker = fixture_broker(case)
        result = renderer.render(FIXTURE_ROOT, broker.settings, broker)
        if result["status"] != expected:
            raise RuntimeUnavailable("Controlled fixture failed: " + case + "; " +
                json.dumps(result_details(result)) + "; diagnostics: " + str(renderer.diagnostics_dir))
        verify_fidelity_fixture(case, result, broker)
        verify_explicit_fixture(case, result, broker)
        if case in {"success", "redirect", "redirect_chain", "parser_asset_queue", "serial_page_budget"}:
            if ({page["viewport"] for page in result["pages"]} != {"desktop", "mobile"}
                    or not all(page["screenshot"] and "Precision machining" in page["visible_text"] for page in result["pages"])):
                raise RuntimeUnavailable("Fixture screenshots or visible text were missing.")
        if case in FIXTURE_FINAL_URLS:
            final_url = FIXTURE_FINAL_URLS[case]
            if (result.get("browser_failures") or result.get("denied")
                    or not all(page["final_url"] == final_url and page["http_status"] == 200 for page in result["pages"])
                    or sum(event["url"] == final_url for event in broker.events) != 2):
                raise RuntimeUnavailable("Redirect lifecycle fixture failed: " + json.dumps(result_details(result)))
            if case == "redirect_chain" and sum(event["url"] == FIXTURE_ROOT + "public/mark.svg" for event in broker.events) != 2:
                raise RuntimeUnavailable("Redirect destination document base URL was incorrect.")
        if case == "robots_subresource_denial":
            if (len(result["pages"]) != 2 or not all(page["screenshot"] and page["visible_text"] for page in result["pages"])
                    or sum(event["url"] == "https://assets.fixtures.capture-selftest.net/robots.txt" for event in broker.events) != 1):
                raise RuntimeUnavailable("Denied assets must remain blocked with partial evidence and one robots request.")
        if case == "parser_asset_queue":
            for viewport in ("desktop", "mobile"):
                trace = [item for item in result["broker_rpc"]["requests"] if item["viewport"] == viewport]
                script = next(item for item in trace if item["resource"] == "script")
                images = [item for item in trace if item["resource"] == "image"]
                if len(images) != 4 or script["sent_ms"] >= max(item["sent_ms"] for item in images):
                    raise RuntimeUnavailable("Parser dependency did not overtake queued images.")
        results[case] = result["status"]
        if case == "serial_page_budget":
            if result["denied"] or result["browser_failures"]:
                raise RuntimeUnavailable("Serial page budget fixture had denied or failed requests.")
            for page in result["pages"]:
                trace = [r for r in result["broker_rpc"]["requests"] if r["viewport"] == page["viewport"]]
                scripts = [r for r in trace if r["resource"] == "script"]
                images = [r for r in trace if r["resource"] == "image"]
                if (page["page_elapsed_ms"] <= 20000 or page["page_elapsed_ms"] > broker.settings.page_timeout_ms
                        or page["outstanding_requests"] or len(scripts) != 21 or len(images) != 5
                        or any(r["state"] != "replied" for r in trace)
                        or max(r["done_ms"] for r in images) - max(r["done_ms"] for r in scripts) <= 2000):
                    raise RuntimeUnavailable("Serial navigation/readiness budget regression: " + json.dumps(result_details(result)))
    from app.capture import verify_restart_fixture
    results["restart_recovery"] = verify_restart_fixture(renderer)
    proof = {"created_at": int(time.time()), "image": renderer.image,
             "fingerprint": fingerprint(), "fixtures": results}
    PROOF.parent.mkdir(parents=True, exist_ok=True)
    PROOF.write_text(json.dumps(proof, indent=2), encoding="utf-8")
    return proof


def require_verified_runtime():
    if not PROOF.is_file():
        raise RuntimeUnavailable("External capture is disabled until `python -m app capture-doctor --verify` succeeds.")
    try:
        proof = json.loads(PROOF.read_text(encoding="utf-8"))
        valid = (0 <= time.time() - proof["created_at"] < 86400 and proof["fingerprint"] == fingerprint()
                 and proof["fixtures"] == {**FIXTURE_EXPECTATIONS, "restart_recovery": "success"}
                 and isinstance(proof["image"], str))
    except (KeyError, ValueError):
        valid = False
    if valid:
        # An unreachable engine is reported as such, never as a stale verification (the recorded check is current).
        try:
            valid = proof["image"] == image_identity()
        except RuntimeUnavailable as exc:
            raise RuntimeUnavailable("Docker is unavailable, so the capture verification cannot be confirmed (the "
                                     "recorded check itself is current). " + str(exc)[-400:]) from None
    if not valid:
        raise RuntimeUnavailable("Capture verification is stale. Run `python -m app capture-doctor --verify` again.")
    return Renderer(proof["image"])
