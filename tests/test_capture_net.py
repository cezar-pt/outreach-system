import socket
from unittest.mock import Mock
import pytest

from app.capture_net import (Broker, CaptureBlocked, CaptureSettings, CaptureTimeout,
    Response, checked_url, pinned_get, public_address, resolve_public)


@pytest.mark.parametrize("address", ["127.0.0.1", "0.0.0.0", "10.0.0.1", "172.16.0.1", "192.168.1.1",
    "169.254.169.254", "100.100.100.200", "100.64.0.1", "224.0.0.1", "255.255.255.255",
    "192.0.2.1", "198.18.0.1", "::", "::1", "fe80::1", "fc00::1", "ff02::1",
    "::ffff:127.0.0.1", "::ffff:8.8.8.8", "64:ff9b::a00:1", "2002:0808:0808::1", "2001:db8::1"])
def test_connection_policy_blocks_nonpublic_and_transition_addresses(address):
    with pytest.raises(CaptureBlocked):
        public_address(address)


@pytest.mark.parametrize("address", ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"])
def test_public_unicast_addresses(address):
    assert public_address(address) == address


@pytest.mark.parametrize("url", ["file:///etc/passwd", "http://user:pass@business.com/", "http://127.0.0.1/",
    "https://business.com:8080/", "https://business.local/", "https://demo.example.com/",
    "https://business.com\\@127.0.0.1/", "https://business.com/\nprivate", "https://business.com/login",
    "https://business.com/%61dmin/", "https://business.com | https://other.com"])
def test_network_url_policy_is_stricter_than_import_validation(url):
    with pytest.raises(CaptureBlocked):
        checked_url(url)


def test_mixed_dns_answers_poison_all_records(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0))])
    with pytest.raises(CaptureBlocked):
        resolve_public("business.com", 443, 1)


def test_pinned_socket_never_resolves_hostname_again_and_checks_peer(monkeypatch):
    sock = Mock()
    sock.getpeername.return_value = ("127.0.0.1", 80)
    monkeypatch.setattr(socket, "socket", lambda *args: sock)
    dns = Mock(side_effect=AssertionError("DNS must not be used by connector"))
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    with pytest.raises(CaptureBlocked, match="non_public_address"):
        pinned_get("http://business.com/", "1.1.1.1", 1, 1024)
    sock.connect.assert_called_once_with(("1.1.1.1", 80))
    dns.assert_not_called()
    sock.close.assert_called_once()


def test_pinned_https_retains_certificate_validation_and_server_hostname(monkeypatch):
    import app.capture_net as net
    sock = Mock()
    sock.getpeername.return_value = ("1.1.1.1", 443)
    monkeypatch.setattr(socket, "socket", lambda *args: sock)
    context = Mock()
    context.wrap_socket.return_value = sock
    factory = Mock(return_value=context)
    monkeypatch.setattr(net.ssl, "create_default_context", factory)
    response = Mock(status=200)
    response.getheaders.return_value = [("Content-Type", "text/html")]
    response.read1.side_effect = [b"hi", b""]
    conn = Mock()
    conn.getresponse.return_value = response
    monkeypatch.setattr(net.http.client, "HTTPConnection", lambda *args, **kwargs: conn)
    assert pinned_get("https://business.com/about", "1.1.1.1", 1, 1024).body == b"hi"
    factory.assert_called_once_with()
    context.wrap_socket.assert_called_once_with(sock, server_hostname="business.com")
    assert conn.auto_open == 0
    assert conn.request.call_args.args[:2] == ("GET", "/about")
    assert "Authorization" not in conn.request.call_args.kwargs["headers"]


def make_broker(transport, resolver=None, settings=None):
    def serve(url, *args):
        if url.endswith("/robots.txt"):
            return Response(404, {"content-type": "text/plain"}, b"")
        return transport(url, *args)
    return Broker("https://business.com/", settings, resolver=resolver or (lambda *args: ["1.1.1.1"]), transport=serve)


def test_rebinding_second_resolution_stops_before_transport():
    calls = []
    answers = iter([["1.1.1.1"], ["127.0.0.1"]])  # robots public, then page private
    broker = make_broker(lambda *args: calls.append(args), resolver=lambda *args: next(answers))
    with pytest.raises(CaptureBlocked):
        broker.fetch("https://business.com/")
    assert not calls


def test_redirect_to_private_address_is_blocked_before_following():
    paths = []
    answers = iter([["1.1.1.1"], ["1.1.1.1"], ["10.0.0.1"]])
    def redirect(url, *args):
        paths.append(url)
        return Response(302, {"location": "https://business.com/private"}, b"")
    broker = make_broker(redirect, resolver=lambda *args: next(answers))
    with pytest.raises(CaptureBlocked):
        broker.fetch("https://business.com/")
    assert broker.requests == 2  # robots and initial document only
    assert paths == ["https://business.com/"]


def test_private_subresource_mixed_dns_is_blocked():
    transport = Mock()
    broker = make_broker(transport, resolver=lambda *args: ["1.1.1.1", "192.168.1.1"])
    with pytest.raises(CaptureBlocked):
        broker.fetch("https://assets.business.com/pixel.png", resource="image")
    transport.assert_not_called()


@pytest.mark.parametrize("kwargs", [{"method": "POST"}, {"resource": "fetch"}, {"resource": "xhr"},
    {"resource": "websocket"}, {"frame": "subframe"}])
def test_interactive_requests_never_reach_transport(kwargs):
    transport = Mock()
    broker = make_broker(transport)
    with pytest.raises(CaptureBlocked):
        broker.fetch("https://business.com/", **kwargs)
    transport.assert_not_called()


def test_third_party_documents_cannot_be_crawled():
    broker = make_broker(Mock())
    with pytest.raises(CaptureBlocked, match="cross_site_document"):
        broker.fetch("https://thirdparty.com/list")
    assert broker.requests == 0


def test_response_size_and_request_count_limits():
    broker = make_broker(lambda *args: Response(200, {"content-type": "text/html"}, b"x" * 11),
                         settings=CaptureSettings(max_response_bytes=10))
    with pytest.raises(CaptureBlocked, match="response_too_large"):
        broker.fetch("https://business.com/")
    broker = make_broker(Mock(), settings=CaptureSettings(max_requests=1))
    with pytest.raises(CaptureBlocked, match="request_limit"):
        broker.fetch("https://business.com/")


def test_robots_disallow_is_enforced_without_requesting_page():
    paths = []
    def transport(url, *args):
        paths.append(url)
        return Response(200, {"content-type": "text/plain"}, b"User-agent: *\nDisallow: /\n")
    broker = Broker("https://business.com/", resolver=lambda *args: ["1.1.1.1"], transport=transport)
    with pytest.raises(CaptureBlocked, match="robots_disallowed"):
        broker.fetch("https://business.com/")
    assert paths == ["https://business.com/robots.txt"]


def test_html_fallback_is_not_mistaken_for_permission_in_robots():
    broker = Broker("https://business.com/", resolver=lambda *args: ["1.1.1.1"],
        transport=lambda *args: Response(200, {"content-type": "text/html"}, b"<h1>Catch-all page</h1>"))
    with pytest.raises(CaptureBlocked, match="robots_not_plain_text"):
        broker.fetch("https://business.com/")
    assert broker.requests == 1


def test_transport_timeouts_remain_visible():
    def timeout(*args):
        raise CaptureTimeout("fixture_timeout")
    broker = make_broker(timeout)
    with pytest.raises(CaptureTimeout):
        broker.fetch("https://business.com/")
    assert broker.blocked[-1]["reason"] == "fixture_timeout"


def test_settings_cannot_disable_reviewed_limits():
    with pytest.raises(ValueError):
        CaptureSettings(max_pages=100)
    with pytest.raises(ValueError):
        CaptureSettings(policy_version="disable-security")


def test_font_query_pipe_is_encoded_without_changing_destination():
    urls = []
    broker = make_broker(lambda url, *args: urls.append(url) or Response(200, {"content-type": "text/css"}, b""))
    broker.fetch("https://business.com/css?family=Fjalla+One|Open+Sans&other=%7C", resource="stylesheet")
    assert urls == ["https://business.com/css?family=Fjalla+One%7COpen+Sans&other=%7C"]


@pytest.mark.parametrize("url", ["https://business.com|127.0.0.1/css?x=a|b", "https://business.com/path|other?x=a|b",
    "https://user:secret@business.com/css?x=a|b", "https://127.0.0.1/css?x=a|b", "https://business.com:8080/css?x=a|b"])
def test_query_encoding_does_not_repair_unsafe_authority_or_path(url):
    with pytest.raises(CaptureBlocked):
        checked_url(url)


def test_refused_robots_is_cached_for_this_attempt_without_fetching_assets():
    urls = []
    def transport(url, *args):
        urls.append(url)
        return Response(403, {"content-type": "text/plain"}, b"Denied")
    broker = Broker("https://business.com/", resolver=lambda *args: ["1.1.1.1"], transport=transport)
    for path in ["one.png", "two.png"]:
        with pytest.raises(CaptureBlocked, match="robots_unavailable_or_denied"):
            broker.fetch("https://business.com/" + path, resource="image")
    assert urls == ["https://business.com/robots.txt"]
    assert len(broker.blocked) == 2 and broker.requests == 1
    assert broker.robots_decisions[0]["http_status"] == 403
    assert broker.robots_decisions[0]["text"] == "Denied"
    # A separate capture has a separate cache; this is not a permanent suppression.
    other = Broker("https://business.com/", resolver=lambda *args: ["1.1.1.1"], transport=transport)
    with pytest.raises(CaptureBlocked):
        other.fetch("https://business.com/one.png", resource="image")
    assert len(urls) == 2


def test_robots_directives_and_redirect_source_are_retained():
    def transport(url, *args):
        if url.endswith("/robots.txt"):
            return Response(301, {"location": "/?robots=1"}, b"")
        return Response(200, {"content-type": "text/plain"}, b"User-agent: *\nDisallow: /private\n")
    broker = Broker("https://business.com/", resolver=lambda *args: ["1.1.1.1"], transport=transport)
    with pytest.raises(CaptureBlocked, match="robots_disallowed"):
        broker.fetch("https://business.com/private")
    policy = broker.robots_decisions[0]
    assert policy["source_url"] == "https://business.com/robots.txt"
    assert policy["final_url"] == "https://business.com/?robots=1"
    assert "Disallow: /private" in policy["text"] and not policy["truncated"]


def test_failed_get_retains_url_phase_and_transport_operation():
    def transport(*args):
        error = CaptureTimeout("network_timeout")
        error.operation = "response_body"
        raise error
    broker = make_broker(transport)
    with pytest.raises(CaptureTimeout):
        broker.fetch("https://business.com/logo.png", resource="image")
    failure = broker.failures[-1]
    assert failure["url"] == "https://business.com/logo.png"
    assert failure["phase"] == "http_get" and failure["transport_operation"] == "response_body"
    assert failure["elapsed_ms"] >= 0


def test_tcp_timeout_identifies_connect_without_retrying_or_resolving(monkeypatch):
    sock = Mock()
    sock.connect.side_effect = socket.timeout("controlled timeout")
    monkeypatch.setattr(socket, "socket", lambda *args: sock)
    with pytest.raises(CaptureTimeout) as failure:
        pinned_get("https://business.com/", "1.1.1.1", 1, 1024)
    assert failure.value.operation == "tcp_connect"
    sock.connect.assert_called_once_with(("1.1.1.1", 443))


@pytest.mark.parametrize("declared", [False, True])
def test_body_reader_never_reads_a_sentinel_past_the_remaining_byte_limit(monkeypatch, declared):
    import app.capture_net as net
    sock = Mock(); sock.getpeername.return_value = ("1.1.1.1", 80)
    monkeypatch.setattr(socket, "socket", lambda *args: sock)
    response = Mock(status=200)
    response.getheaders.return_value = [("Content-Type", "image/png")] + ([("Content-Length", "4")] if declared else [])
    response.read1.return_value = b"four"
    conn = Mock(); conn.getresponse.return_value = response
    monkeypatch.setattr(net.http.client, "HTTPConnection", lambda *args, **kwargs: conn)
    if declared:
        assert pinned_get("http://business.com/image.png", "1.1.1.1", 1, 4).body == b"four"
    else:
        with pytest.raises(CaptureBlocked, match="response_size_limit") as error:
            pinned_get("http://business.com/image.png", "1.1.1.1", 1, 4)
        assert error.value.received_bytes == 4
    response.read1.assert_called_once_with(4)
