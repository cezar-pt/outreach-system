"""The only network-capable component. Numeric-address sockets prevent DNS rebinding.

The browser has NO network interface other than its private loopback namespace.
Every document, redirect and subresource must come through this bounded broker.
No proxy environment, cookies, credentials or browser-supplied headers are used.
"""
from dataclasses import asdict, dataclass
import hashlib
import http.client
import ipaddress
import queue
import re
import socket
import ssl
import threading
import time
from urllib.parse import parse_qsl, quote, unquote, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

from app.normalize import public_url



def user_agent():
    """Identifies captures with the operator's configured contact address."""
    from app import identity
    return identity.load().user_agent
POLICY_VERSION = "capture-b-1"


class CaptureBlocked(ValueError):
    pass


class CaptureTimeout(TimeoutError):
    pass


@dataclass(frozen=True)
class CaptureSettings:
    max_pages: int = 4
    max_requests: int = 120
    # Website builders (Wix, for example) serve homepages of 2-3 MiB of HTML; 4 MiB per response keeps them
    # capturable while the 32 MiB per-capture total and every other limit stay as reviewed.
    max_response_bytes: int = 4 * 1024 * 1024
    max_total_bytes: int = 32 * 1024 * 1024
    timeout_seconds: int = 10
    total_seconds: int = 180
    # Shared navigation, asset readiness and evidence budget per page/viewport.
    # Serial, rate-limited parser dependencies can legitimately exceed 20s.
    page_timeout_ms: int = 75000
    max_text_chars: int = 80000
    policy_version: str = POLICY_VERSION
    # Explicit same-site source pages, captured instead of the homepage and link discovery.
    # Empty means automatic discovery. Same-site checks against the lead's website happen when
    # queued, and the broker still checks every request, redirect and address.
    pages: tuple = ()

    def __post_init__(self):
        limits = {"max_pages": 4, "max_requests": 120, "max_response_bytes": 4 * 1024 * 1024,
                  "max_total_bytes": 32 * 1024 * 1024, "timeout_seconds": 10,
                  "total_seconds": 180, "page_timeout_ms": 75000, "max_text_chars": 80000}
        if any(not isinstance(getattr(self, key), int) or not 1 <= getattr(self, key) <= value
               for key, value in limits.items()) or self.policy_version != POLICY_VERSION:
            raise ValueError("Capture settings exceed the reviewed policy limits.")
        if not isinstance(self.pages, (list, tuple)):
            raise ValueError("Explicit capture pages must be a list of URLs.")
        object.__setattr__(self, "pages", tuple(self.pages))  # a JSON round trip yields a list
        if (len(self.pages) > self.max_pages - 1 or len(set(self.pages)) != len(self.pages)
                or any(not isinstance(page, str) or checked_url(page) != page or urlsplit(page).query
                       for page in self.pages)):
            raise ValueError("Explicit capture pages must be distinct canonical public URLs without queries, "
                             "within the page limit.")

    def dictionary(self):
        values = asdict(self)
        if self.pages:
            values["pages"] = list(self.pages)
        else:
            del values["pages"]  # Discovery requests keep their original settings record.
        return values


DIVI_STATIC = {
    "/wp-content/themes/Divi/core/admin/fonts/modules/all/modules.woff": "font",
    "/wp-content/themes/Divi/core/admin/fonts/modules/all/modules.woff2": "font",
    "/wp-content/themes/Divi/core/admin/fonts/modules/all/modules.ttf": "font",
    # Separately reviewed script policy: one public theme bundle, NOT *.js or
    # an admin endpoint. Requires script resource type and JavaScript MIME.
    "/wp-content/themes/Divi/core/admin/js/common.js": "script",
}


def static_dependency(parsed, resource):
    query = parse_qsl(parsed.query, keep_blank_values=True)
    return (DIVI_STATIC.get(parsed.path) == resource
            and (not parsed.query or len(query) == 1 and query[0][0] == "ver"
                 and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", query[0][1]) is not None))


def checked_url(value, *, resource="document"):
    if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 for c in value) or "\\" in value:
        raise CaptureBlocked("invalid_url")
    try:
        normalized, _ = public_url(value)
    except ValueError:
        raise CaptureBlocked("invalid_url") from None
    if not normalized:
        raise CaptureBlocked("missing_website")
    parsed = urlsplit(normalized)
    if "|" in parsed.netloc or "|" in parsed.path:
        raise CaptureBlocked("invalid_url")
    # Google Fonts uses pipes as query data. Encode only that component; never
    # repair an authority/path, decode percent escapes, or alter a destination.
    normalized = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query.replace("|", "%7C"), ""))
    host = parsed.hostname
    if host in {"example.com", "example.net", "example.org"} or host.endswith(
            (".example.com", ".example.net", ".example.org", ".test", ".example", ".onion")):
        raise CaptureBlocked("reserved_hostname")
    if (re.search(r"(?:^|/)(?:login|log-in|signin|sign-in|logout|admin|account|checkout|cart)(?:/|$)",
                  unquote(parsed.path), re.I) and not static_dependency(parsed, resource)):
        raise CaptureBlocked("interactive_path")
    return normalized


def validate_static_response(url, resource, response):
    if not static_dependency(urlsplit(url), resource) or response.status in {301, 302, 303, 307, 308}:
        return
    mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if resource == "script":
        valid = mime in {"text/javascript", "application/javascript", "application/x-javascript"}
    else:
        signatures = {"woff": b"wOFF", "woff2": b"wOF2", "ttf": b"\x00\x01\x00\x00"}
        valid = (mime in {"font/woff", "font/woff2", "font/ttf", "application/font-woff",
                          "application/x-font-woff", "application/x-font-ttf", "application/font-sfnt",
                          "application/octet-stream"}
                 and response.body.startswith(signatures[urlsplit(url).path.rsplit(".", 1)[1]]))
    if response.status != 200 or not valid:
        raise CaptureBlocked("static_dependency_type_mismatch")


def public_address(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise CaptureBlocked("invalid_dns_address") from None
    if (not address.is_global or address.is_multicast or address.is_reserved or address.is_unspecified
            or address.is_loopback or address.is_link_local or address.is_private):
        raise CaptureBlocked("non_public_address")
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped or address.sixtofour or address.teredo or any(address in ipaddress.ip_network(net)
                for net in ("64:ff9b::/96", "64:ff9b:1::/48", "2001::/23")):
            raise CaptureBlocked("transition_or_reserved_address")
    return str(address)


def same_site(first, second):
    def host(url):
        name = urlsplit(url).hostname or ""
        return name[4:] if name.startswith("www.") else name
    return host(first) == host(second)


def resolve_public(host, port, timeout):
    result = queue.Queue(maxsize=1)

    def query():
        try:
            result.put(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except OSError:
            result.put(CaptureBlocked("dns_failed"))
    threading.Thread(target=query, daemon=True).start()
    try:
        records = result.get(timeout=timeout)
    except queue.Empty:
        raise CaptureTimeout("dns_timeout") from None
    if isinstance(records, Exception):
        raise records
    # One private answer poisons the entire answer set. Never select a public answer
    # while ignoring a private AAAA/A sibling.
    addresses = list(dict.fromkeys(public_address(record[4][0]) for record in records))
    if not addresses:
        raise CaptureBlocked("dns_empty")
    return addresses


@dataclass
class Response:
    status: int
    headers: dict
    body: bytes


def pinned_get(url, address, timeout, limit):
    """Connect once to this numeric IP; retain original hostname for Host/SNI/TLS."""
    address = public_address(address)
    parsed = urlsplit(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    raw = socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM)
    conn = None
    expired = threading.Event()

    def abort_slow_response():
        expired.set()
        try:
            raw.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        raw.close()
    # Enforce a wall-clock deadline across connect, TLS, status line, headers and
    # chunk parsing. Socket idle timeouts alone do not stop slowloris responses.
    deadline_timer = threading.Timer(timeout, abort_slow_response)
    deadline_timer.daemon = True
    deadline_timer.start()
    operation = "tcp_connect"
    size = 0
    try:
        raw.settimeout(timeout)
        raw.connect((address, port))  # numeric only: no second DNS lookup
        if public_address(raw.getpeername()[0]) != address:
            raise CaptureBlocked("peer_address_mismatch")
        if parsed.scheme == "https":
            operation = "tls_handshake"
            context = ssl.create_default_context()
            context.set_alpn_protocols(["http/1.1"])
            raw = context.wrap_socket(raw, server_hostname=parsed.hostname)
            if public_address(raw.getpeername()[0]) != address:
                raise CaptureBlocked("tls_peer_mismatch")
        conn = http.client.HTTPConnection(parsed.hostname, port, timeout=timeout)
        conn.auto_open = 0  # a dropped socket must never reconnect by hostname
        conn.sock = raw
        operation = "http_headers"
        target = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
        if parsed.query:
            target += "?" + quote(parsed.query, safe="%:@!$&'()*+,;=/?-._~")
        conn.request("GET", target, headers={"Host": parsed.netloc, "User-Agent": user_agent(),
                     "Accept": "*/*", "Accept-Encoding": "identity", "Connection": "close"})
        response = conn.getresponse()
        headers = {key.lower(): value for key, value in response.getheaders()}
        if sum(len(key) + len(value) for key, value in response.getheaders()) > 32768:
            raise CaptureBlocked("headers_too_large")
        if headers.get("content-encoding", "identity").lower() not in {"", "identity"}:
            raise CaptureBlocked("compressed_response_not_supported")
        length = headers.get("content-length")
        if length and (not length.isdigit() or int(length) > limit):
            raise CaptureBlocked("response_too_large")
        # Bound both memory and slow trickle responses, not just socket idle time.
        operation = "response_body"
        deadline, parts = time.monotonic() + timeout, []
        while True:
            if size == limit:
                if length and size == int(length):
                    break
                # Do not read an extra sentinel byte past the hard allowance.
                # Without a declared length, EOF cannot be established here.
                raise CaptureBlocked("response_size_limit")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CaptureTimeout("response_timeout")
            if conn.sock:
                conn.sock.settimeout(remaining)
            part = response.read1(min(65536, limit - size))
            if not part:
                break
            parts.append(part)
            size += len(part)
            if size > limit:
                raise CaptureBlocked("response_too_large")
        return Response(response.status, headers, b"".join(parts))
    except (socket.timeout, TimeoutError):
        error = CaptureTimeout("network_timeout")
        error.operation = operation
        error.received_bytes = size
        raise error from None
    except (OSError, http.client.HTTPException) as exc:
        exc.received_bytes = size
        if expired.is_set():
            error = CaptureTimeout("network_timeout")
            error.operation = operation
            error.received_bytes = size
            raise error from None
        raise
    except CaptureBlocked as exc:
        exc.received_bytes = size
        raise
    finally:
        deadline_timer.cancel()
        if conn:
            conn.close()
        raw.close()


class Broker:
    def __init__(self, root, settings=None, *, resolver=resolve_public, transport=pinned_get):
        self.root = checked_url(root)
        self.settings = settings or CaptureSettings()
        self.resolver, self.transport = resolver, transport
        self.started = time.monotonic()
        self.requests, self.bytes = 0, 0
        self.events, self.robots, self.next_allowed = [], {}, {}
        self.blocked = []
        self.failures, self.robots_decisions = [], []
        self.robots_errors = {}
        self.viewport_requests = {"desktop": 0, "mobile": 0}
        self.active_viewport = None

    def _request(self, url):
        operation = {"url": url, "phase": "budget", "viewport": self.active_viewport}
        started = time.monotonic()
        try:
            response = self._perform_request(url, operation)
            self.events[-1].update(elapsed_ms=round((time.monotonic() - started) * 1000),
                started_ms=round((started - self.started) * 1000),
                viewport=self.active_viewport,
                timings_ms={key: operation.get(key, 0) for key in ("dns_ms", "crawl_delay_ms", "http_get_ms")})
            return response
        except (CaptureBlocked, CaptureTimeout, OSError, http.client.HTTPException) as exc:
            self.failures.append({**operation, "reason": str(exc)[:1000],
                "transport_operation": getattr(exc, "operation", None),
                "elapsed_ms": round((time.monotonic() - started) * 1000)})
            raise

    def _perform_request(self, url, operation):
        remaining = self.settings.total_seconds - (time.monotonic() - self.started)
        if remaining <= 0:
            raise CaptureTimeout("capture_timeout")
        if self.requests >= self.settings.max_requests:
            raise CaptureBlocked("request_limit")
        # Equal, non-borrowable HTTP reservations include robots, redirects and
        # failed GETs. Desktop cannot consume mobile's half of the same 120 cap.
        if (self.active_viewport and self.viewport_requests[self.active_viewport]
                >= self.settings.max_requests // 2):
            raise CaptureBlocked("viewport_http_request_limit")
        if self.bytes >= self.settings.max_total_bytes:
            raise CaptureBlocked("total_byte_limit")
        self.requests += 1
        if self.active_viewport:
            self.viewport_requests[self.active_viewport] += 1
        timeout = min(self.settings.timeout_seconds, remaining)
        parsed = urlsplit(url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        operation["phase"] = "dns"
        phase_started = time.monotonic()
        addresses = self.resolver(parsed.hostname, port, timeout)
        operation["dns_ms"] = round((time.monotonic() - phase_started) * 1000)
        # Even injected resolvers used by tests cannot bypass address validation.
        for address in addresses:
            public_address(address)
        if not addresses:
            raise CaptureBlocked("dns_empty")
        operation["address"] = addresses[0]
        origin = f"{parsed.scheme}://{parsed.netloc}"
        wait = self.next_allowed.get(origin, 0) - time.monotonic()
        remaining = self.settings.total_seconds - (time.monotonic() - self.started)
        if remaining <= 0:
            raise CaptureTimeout("capture_timeout")
        if wait > 0:
            operation["phase"] = "crawl_delay"
            if wait >= remaining:
                raise CaptureTimeout("crawl_delay_exceeds_budget")
            phase_started = time.monotonic()
            time.sleep(wait)
            operation["crawl_delay_ms"] = round((time.monotonic() - phase_started) * 1000)
        remaining = self.settings.total_seconds - (time.monotonic() - self.started)
        if remaining <= 0:
            raise CaptureTimeout("capture_timeout")
        timeout = min(self.settings.timeout_seconds, remaining)
        operation["phase"] = "http_get"
        phase_started = time.monotonic()
        remaining_bytes = self.settings.max_total_bytes - self.bytes
        try:
            response = self.transport(url, addresses[0], timeout,
                                      min(self.settings.max_response_bytes, remaining_bytes))
        except (CaptureBlocked, CaptureTimeout, OSError, http.client.HTTPException) as exc:
            self.bytes += getattr(exc, "received_bytes", 0)
            if str(exc) in {"response_too_large", "response_size_limit"} and remaining_bytes < self.settings.max_response_bytes:
                raise CaptureBlocked("total_byte_limit") from None
            raise
        operation["http_get_ms"] = round((time.monotonic() - phase_started) * 1000)
        self.bytes += len(response.body)
        if self.bytes > self.settings.max_total_bytes:
            raise CaptureBlocked("total_byte_limit")
        if len(response.body) > self.settings.max_response_bytes:
            raise CaptureBlocked("response_too_large")
        self.next_allowed[origin] = time.monotonic() + max(.25, self.robots.get(origin, (None, 0))[1])
        self.events.append({"url": url, "address": addresses[0], "http_status": response.status,
                            "bytes": len(response.body), "sha256": hashlib.sha256(response.body).hexdigest()})
        return response

    def _robots(self, url):
        parsed = urlsplit(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin in self.robots_errors:
            raise CaptureBlocked(self.robots_errors[origin])
        if origin not in self.robots:
            target = origin + "/robots.txt"
            response = self._follow(target, check_robots=False, document=True)
            decision = {"origin": origin, "source_url": target, "final_url": self.events[-1]["url"],
                "http_status": response.status, "sha256": hashlib.sha256(response.body).hexdigest(),
                "text": response.body[:32768].decode("utf-8", errors="replace")
                        if response.headers.get("content-type", "text/plain").lower().startswith("text/plain") else "",
                "truncated": len(response.body) > 32768}
            self.robots_decisions.append(decision)
            rules = RobotFileParser()
            if response.status == 404:
                rules.parse([])
            elif response.status == 200:
                if not response.headers.get("content-type", "text/plain").lower().startswith("text/plain"):
                    self.robots_errors[origin] = "robots_not_plain_text"
                    decision["reason"] = "robots_not_plain_text"
                    raise CaptureBlocked("robots_not_plain_text")
                rules.parse(response.body.decode("utf-8", errors="replace").splitlines())
            else:
                # Cache a definitive refusal only for this capture. Retrying a
                # 403 for every image/font wastes requests; it never grants access.
                self.robots_errors[origin] = "robots_unavailable_or_denied"
                decision["reason"] = "robots_unavailable_or_denied"
                raise CaptureBlocked("robots_unavailable_or_denied")
            delay = rules.crawl_delay(user_agent()) or 0
            rate = rules.request_rate(user_agent())
            if rate:
                delay = max(delay, rate.seconds / rate.requests)
            self.robots[origin] = rules, delay
        if not self.robots[origin][0].can_fetch(user_agent(), url):
            raise CaptureBlocked("robots_disallowed")

    def _follow(self, url, *, check_robots, document):
        anchor = url
        for _ in range(6):
            url = checked_url(url)
            if document and not same_site(anchor, url):
                raise CaptureBlocked("cross_site_document")
            if check_robots:
                self._robots(url)
            response = self._request(url)
            if response.status not in {301, 302, 303, 307, 308}:
                return response
            if "location" not in response.headers:
                raise CaptureBlocked("redirect_without_location")
            url = urljoin(url, response.headers["location"])
        raise CaptureBlocked("redirect_limit")

    def fetch(self, url, *, method="GET", resource="document", frame="main", viewport=None):
        if viewport not in {None, "desktop", "mobile"}:
            raise CaptureBlocked("invalid_viewport")
        self.active_viewport = viewport
        try:
            url = checked_url(url, resource=resource)
            if method != "GET" or resource not in {"document", "stylesheet", "script", "image", "font"}:
                raise CaptureBlocked("interactive_or_unsupported_request")
            if frame != "main":
                raise CaptureBlocked("subframe_blocked")
            dependency = static_dependency(urlsplit(url), resource)
            if dependency and not same_site(self.root, url):
                raise CaptureBlocked("cross_site_admin_dependency")
            if resource == "document" and not same_site(self.root, url):
                raise CaptureBlocked("cross_site_document")
            # Return one validated hop to the worker. It must explicitly reissue
            # documents or broker resources; never fulfill Chromium with a 3xx.
            self._robots(url)
            response = self._request(url)
            if response.status in {301, 302, 303, 307, 308}:
                if "location" not in response.headers:
                    raise CaptureBlocked("redirect_without_location")
                location = urljoin(url, response.headers["location"])
                location = checked_url(location, resource=resource)
                if dependency and (not same_site(url, location)
                                   or urlsplit(location).path != urlsplit(url).path):
                    raise CaptureBlocked("static_dependency_redirect_mismatch")
                if resource == "document" and not same_site(self.root, location):
                    raise CaptureBlocked("cross_site_document")
                target = urlsplit(location)
                addresses = self.resolver(target.hostname, target.port or (443 if target.scheme == "https" else 80), self.settings.timeout_seconds)
                if not addresses:
                    raise CaptureBlocked("dns_empty")
                for address in addresses:
                    public_address(address)
                response.headers["location"] = location
            if "attachment" in response.headers.get("content-disposition", "").lower():
                raise CaptureBlocked("download_blocked")
            if resource == "document" and response.status == 200 and not response.headers.get("content-type", "").lower().startswith(("text/html", "application/xhtml+xml")):
                raise CaptureBlocked("non_html_document")
            validate_static_response(url, resource, response)
            return response
        except (CaptureBlocked, CaptureTimeout) as exc:
            self.blocked.append({"url": str(url)[:2048], "reason": str(exc)})
            raise
        except (OSError, http.client.HTTPException):
            self.blocked.append({"url": str(url)[:2048], "reason": "network_error"})
            raise CaptureBlocked("network_error") from None
        finally:
            self.active_viewport = None
