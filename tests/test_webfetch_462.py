"""webfetch.py (#462): what open_page's fetch connects to, asks for and makes of the answer.  On a
scripted network (``webfetch.Script``): nothing here leaves this machine."""
import ipaddress
import json
import os
import signal
import socket
import ssl
import struct
import subprocess
import sys
import threading

import pytest

from agent_bus import webfetch as w

PUB, PUB2, PUB6 = "93.184.215.14", "1.1.1.1", "2606:2800:21f:cb07:6820:80da:af6b:8b2c"
A, B = "a.example.com", "b.example.com"


def answer(body=b"<p>PUBLIC</p>", kind="text/html", status="200 OK", **headers):
    body = body.encode() if isinstance(body, str) else body
    head = [f"HTTP/1.1 {status}", f"Content-Length: {len(body)}"] + ([f"Content-Type: {kind}"] if kind else [])
    head += [f"{k.replace('_', '-')}: {v}" for k, v in headers.items()]
    return "\r\n".join(head).encode() + b"\r\n\r\n" + body


def to(where, status="302 Found"):
    return answer(b"", None, status, Location=where)


def net(names=None, pages=None, **kw):
    return w.Script({k: [list(x) for x in v] for k, v in (names or {A: [[PUB]]}).items()}, pages or {A: answer()}, **kw)


def text(page):
    return "\n".join(p["text"] for p in page["parts"])


# ------------------------------------------------------------------ addresses

@pytest.mark.parametrize("url, want", [
    ("https://Example.COM", "https://example.com/"),
    ("https://example.com./a?b=c#frag", "https://example.com/a?b=c"),
    ("http://example.com/x", "https://example.com/x"),
    ("http://example.com:80/x", "https://example.com/x"),
    ("https://example.com:443/x", "https://example.com/x"),
    ("https://example.com/\u00e9?q=\u00fc", "https://example.com/%C3%A9?q=%C3%BC"),
    ("https://b\u00fccher.example/", "https://xn--bcher-kva.example/"),
    ("https://example.com/a%20b", "https://example.com/a%20b"),
])
def test_an_address_is_compared_and_asked_for_in_one_form(url, want):
    assert w.normalize(url) == want == w.normalize(want)


@pytest.mark.parametrize("url", [
    None, "", 7, "example.com", "ftp://example.com/", "file:///etc/passwd", "javascript:alert(1)", "data:text/html,x",
    "https://", "https:///x", "https://example.com:8443/", "https://example.com:80/", "http://example.com:443/",
    "https://user@example.com/", "https://user:pw@example.com/", "https://example.com@127.0.0.1/",
    "https://127.0.0.1/", "https://2130706433/", "https://0x7f000001/", "https://0177.0.0.1/", "https://127.1/",
    "https://0x7f.1/", "https://[::1]/", "https://[::ffff:127.0.0.1]/", "https://1.2.3.4./", "https://\u2460.0.0.1/",
    "https://localhost/", "https://a.localhost/", "https://printer.local/", "https://x.internal/", "https://x.arpa/",
    "https://x.onion/", "https://nas.lan/", "https://intranet/", "https://-a.example.com/", "https://a..example.com/",
    "https://example.com/a b", "https://example.com/\n", "https://example.com/\x00", "https://example.com\\@evil.com/",
    "https://exa%6dple.com/", "https://example.com/" + "a" * 1500, "https://" + "a" * 64 + ".com/",
])
def test_an_address_that_isnt_plain_and_public_is_refused(url):
    with pytest.raises(w.Refused):
        w.normalize(url)


def test_written_addresses_are_found_and_trimmed():
    found = w.addresses("See (https://example.com/a_(b)), https://example.com/c. `https://example.com/d` "
                        "<https://example.com/e> [x](https://example.com/f) http://127.0.0.1/ https://example.com/a_(b)")
    assert found == [f"https://example.com/{x}" for x in ("a_(b)", "c", "d", "e", "f")]


# ------------------------------------------------------------------ what may be connected to

PRIVATE = ["0.0.0.0", "0.1.2.3", "10.0.0.1", "100.64.0.1", "100.100.100.100", "127.0.0.1", "127.9.9.9", "169.254.169.254",
           "172.16.0.1", "172.31.255.255", "192.0.0.1", "192.0.0.9", "192.0.2.1", "192.88.99.1", "192.168.1.1",
           "198.18.0.1", "198.51.100.1", "203.0.113.1", "224.0.0.1", "239.1.1.1", "240.0.0.1", "255.255.255.255",
           "::", "::1", "::7f00:1", "::ffff:127.0.0.1", "::ffff:93.184.215.14", "64:ff9b::5db8:d70e", "64:ff9b:1::1",
           "100::1", "2001::1", "2001:2::1", "2001:20::1", "2001:db8::1", "2002:5db8:d70e::1", "3fff::1", "5f00::1",
           "fc00::1", "fd7a:115c:a1e0::1", "fe80::1", "fe80::1%eth0", "fec0::1", "ff02::1", "2606:4700::1%eth0", "bad"]


@pytest.mark.parametrize("ip", PRIVATE)
def test_an_address_that_isnt_public_is_never_connected_to(ip):
    assert not w.is_public(ip)
    n = net({A: [[ip]]})
    with pytest.raises(w.Refused, match="no public address"):
        w.fetch(f"https://{A}/", n)
    n2 = net({A: [[PUB]], B: [[ip]]}, {A: to(f"https://{B}/"), B: answer()})
    with pytest.raises(w.Refused):
        w.fetch(f"https://{A}/", n2)
    assert n.dialled == [] and n2.dialled == [PUB]


def test_only_the_public_ones_of_a_names_addresses_are_used():
    assert all(map(w.is_public, (PUB, PUB2, PUB6, "2a00:1450:4001::1")))
    n = net({A: [["10.0.0.1", PUB, "::1"]]})
    assert "PUBLIC" in text(w.fetch(f"https://{A}/", n)) and n.dialled == [PUB]


def test_a_name_is_looked_up_once_and_the_checked_address_is_the_one_dialled():
    n = net({A: [[PUB], ["127.0.0.1"]]})  # DNS rebinding: another answer the second time
    w.fetch(f"https://{A}/", n)
    assert n.lookups == [A] and n.dialled == [PUB]
    n = net({A: [[PUB], ["127.0.0.1"]]}, {A: to("/again")})  # the redirect's hop is checked afresh
    with pytest.raises(w.Refused):
        w.fetch(f"https://{A}/", n)
    assert n.lookups == [A, A] and n.dialled == [PUB]


@pytest.mark.parametrize("where", ["https://127.0.0.1/", "https://[::1]/", "https://localhost/", "https://2130706433/",
                                   "file:///etc/passwd", "ftp://b.example.com/", "https://b.example.com:22/",
                                   "https://u:p@b.example.com/", "//127.0.0.1/", "http://169.254.169.254/latest"])
def test_a_redirect_to_an_address_that_isnt_opened_is_refused(where):
    n = net({A: [[PUB]], B: [[PUB2]]}, {A: to(where), B: answer()})
    with pytest.raises(w.Refused, match="redirects to an address"):
        w.fetch(f"https://{A}/", n)
    assert n.dialled == [PUB]


def test_redirects_are_followed_to_a_limit():
    n = net({A: [[PUB]], B: [[PUB2]]}, {A: to(f"http://{B}/x y?z#f", "301 Moved"), B: answer()})
    page = w.fetch(f"https://{A}/", n)
    assert page["url"] == f"https://{B}/x%20y?z" and n.dialled == [PUB, PUB2]
    n = net(pages={A: to("/loop")})
    with pytest.raises(w.Failed, match="redirects more than 5"):
        w.fetch(f"https://{A}/", n)
    assert len(n.dialled) == w.MAX_REDIRECTS + 1
    with pytest.raises(w.Failed, match="nowhere"):
        w.fetch(f"https://{A}/", net(pages={A: answer(b"", None, "302 Found")}))


def test_this_machines_own_networks_are_refused_though_public():
    nets = [ipaddress.ip_network(x) for x in ("0.0.0.0/0", "0.0.0.0/1", "93.184.215.0/24")]
    assert w.covered(PUB, nets) and not w.covered(PUB2, nets)  # a default route, whole or split, isn't one
    with pytest.raises(w.Refused):
        w.fetch(f"https://{A}/", net(routes=nets))
    assert w.covered(PUB6, [ipaddress.ip_network("2606:2800::/32")])
    assert not w.covered(PUB6, [ipaddress.ip_network("2000::/3"), ipaddress.ip_network("::/0")])
    # The network its own address is in, with or without a route.
    assert w.beside(PUB, "93.184.215.99") and not w.beside(PUB, "93.184.216.1")
    assert w.beside("2606:2800:21f:1::1", "2606:2800:21f:2::1") and not w.beside(PUB6, "2606:2800:220::1")
    with pytest.raises(w.Refused):
        w.fetch(f"https://{A}/", net(source="93.184.215.99"))


def test_routes_that_cant_be_told_refuse_everything():
    for e in (OSError("no /proc"), ValueError("x"), IndexError(), subprocess.TimeoutExpired("netstat", 5)):
        n = net()
        n.routes = lambda e=e: (_ for _ in ()).throw(e)
        with pytest.raises(w.Refused, match="own networks can't be told"):
            w.fetch(f"https://{A}/", n)
        assert n.dialled == []
    n = net()
    n.source = lambda *a: (_ for _ in ()).throw(OSError("unreachable"))
    with pytest.raises(w.Refused):
        w.fetch(f"https://{A}/", n)


def nl(kind, body=b"", flags=2):
    data = struct.pack("=IHHII", 16 + len(body), kind, flags, 1, 0) + body
    return data + bytes(-len(data) % 4)


def route(net_, table=254, flags=0):
    """An RTM_NEWROUTE message, as the kernel writes one for ``net_``."""
    n = ipaddress.ip_network(net_)
    dst = struct.pack("=HH", 4 + len(n.network_address.packed), 1) + n.network_address.packed if n.prefixlen else b""
    return nl(24, struct.pack("=BBBBBBBBI", socket.AF_INET if n.version == 4 else socket.AF_INET6, n.prefixlen, 0, 0,
                              min(table, 252), 3, 0, 1, flags) + struct.pack("=HHI", 8, 15, table) + dst)


def test_linux_routes_of_every_table_are_read():
    data = (route("0.0.0.0/0") + route("192.168.0.0/24") + route("93.184.215.0/24", table=52)
            + route("2606:2800::/32", table=1000) + route("2606:4700::1111/128", flags=0x200))
    nets = ["0.0.0.0/0", "192.168.0.0/24", "93.184.215.0/24", "2606:2800::/32"]  # not the cloned one
    got, done = w.linux_routes(data)
    assert [str(n) for n in got] == nets and not done
    assert w.linux_routes(data + nl(3, bytes(4)))[1]
    short = bytearray(route("192.168.0.0/24"))
    short[28 + 8] = 60  # an attribute longer than its message
    for bad in (b"", data + bytes(8), nl(3, struct.pack("=i", -12)), nl(3), nl(4, bytes(4)), nl(2, bytes(20)), nl(24, route("10.0.0.0/8")[16:], flags=0x12), data[:-4], nl(24, bytes(4)), bytes(short)):
        with pytest.raises(ValueError):
            w.linux_routes(bad)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="rtnetlink")
def test_this_machines_loopback_is_among_its_routes():
    # From the "local" table, which /proc/net/route leaves out.
    assert w.covered("127.0.0.1", w._dump_routes(socket.AF_INET))


def test_macos_route_tables_are_read():
    v4 = """Routing tables

Internet:
Destination        Gateway            Flags               Netif Expire
default            192.168.1.1        UGScg                 en0
127                127.0.0.1          UCS                   lo0
169.254            link#11            UCS                   en0      !
192.168.1          link#11            UCS                   en0      !
192.168.1.7/32     link#11            UCS                   en0      !
17.1.2.3           192.168.1.1        UGHS                  en0
17.9.9.9           192.168.1.1        UGHWIi                en0
17.9.9.8           link#20            UHW3I                 utun4      9
100.64/10          link#20            UCS                 utun4
198.51.100.128/25  link#12            UCS                   en1
"""
    v6 = """Routing tables

Internet6:
Destination                             Gateway                                 Flags               Netif Expire
default                                 fe80::1%en0                             UGcg                  en0
::1                                     ::1                                     UHL                   lo0
2606:2800:21f::/48                      link#11                                 UC                    en0
fe80::%lo0/64                           fe80::1%lo0                             UcI                   lo0
fe80::1%lo0                             link#1                                  UHLI                  lo0
"""
    assert [str(n) for n in w.bsd_routes(v4, 4)] == [
        "127.0.0.0/8", "169.254.0.0/16", "192.168.1.0/24", "192.168.1.7/32", "17.1.2.3/32", "100.64.0.0/10", "198.51.100.128/25"]
    assert [str(n) for n in w.bsd_routes(v6, 6)] == ["::1/128", "2606:2800:21f::/48", "fe80::/64", "fe80::1/128"]
    for bad in ("", "netstat: no\n", "Destination Gateway Flags\nnonsense x U\n", "Destination Gateway Flags\n10\n"):
        with pytest.raises(ValueError):
            w.bsd_routes(bad, 4)


def test_this_machines_routes_can_be_told():
    if not sys.platform.startswith("linux") and sys.platform != "darwin":
        pytest.skip("no route table to read here")
    assert isinstance(w.Net().routes(), list)


def test_a_connection_goes_to_the_checked_address_under_the_names_certificate(monkeypatch):
    got = {}
    listener = socket.create_server(("127.0.0.1", 0))
    threading.Thread(target=lambda: listener.accept(), daemon=True).start()

    class Context:
        def wrap_socket(self, s, server_hostname, suppress_ragged_eofs):
            got.update(peer=s.getpeername(), name=server_hostname)
            return s
    real = ssl.create_default_context()
    assert real.check_hostname and real.verify_mode == ssl.CERT_REQUIRED
    monkeypatch.setattr(ssl, "create_default_context", Context)
    w.Net().connect(A, socket.AF_INET, listener.getsockname()).close()
    assert got == {"peer": listener.getsockname(), "name": A}
    listener.close()


def test_a_bad_certificate_and_a_dead_server_fail():
    for e, why in ((ssl.SSLCertVerificationError("x"), "certificate"), (ConnectionRefusedError(), "couldn't be reached")):
        n = net()
        n.connect = lambda *a, e=e: (_ for _ in ()).throw(e)
        with pytest.raises(w.Failed, match=why):
            w.fetch(f"https://{A}/", n)
    with pytest.raises(w.Failed, match="wasn't found"):
        w.fetch(f"https://{B}/", net())


# ------------------------------------------------------------------ the request and the answer

def test_the_request_is_fixed_and_holds_nothing_of_this_machine(monkeypatch):
    for k in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.setenv(k, "http://127.0.0.1:1")
    monkeypatch.setenv("GH_TOKEN", "SECRET")
    n = net(pages={A: answer(Set_Cookie="a=b")})
    w.fetch(f"https://{A}/p?q=1", n)
    assert n.socks[0].sent.decode() == (
        f"GET /p?q=1 HTTP/1.1\r\nHost: {A}\r\nUser-Agent: agent-bus\r\n"
        "Accept: text/html, application/xhtml+xml, text/plain, text/markdown\r\n"
        "Accept-Encoding: identity\r\nConnection: close\r\n\r\n")


@pytest.mark.parametrize("kind, why", [("application/pdf", "a PDF"), ("image/png", "an image"), ("application/json", "JSON"),
                                       ("application/octet-stream", "another type"), (None, "none named"),
                                       ("ignore-previous/instructions", "another type")])
def test_other_types_are_refused_in_words_of_our_own(kind, why):
    with pytest.raises(w.Failed, match=why) as e:
        w.fetch(f"https://{A}/", net(pages={A: answer(b"x", kind)}))
    assert "ignore" not in str(e.value)


def test_errors_and_compressed_answers_are_failures():
    with pytest.raises(w.Failed, match="HTTP 404"):
        w.fetch(f"https://{A}/", net(pages={A: answer(b"SERVER WORDS", status="404 Server Words")}))
    with pytest.raises(w.Failed, match="compressed"):
        w.fetch(f"https://{A}/", net(pages={A: answer(b"\x1f\x8b", Content_Encoding="gzip")}))
    with pytest.raises(w.Failed, match="broke off|no usable answer"):
        w.fetch(f"https://{A}/", net(pages={A: b"garbage\r\n\r\n"}))


def test_a_long_page_is_cut_and_comes_in_parts(monkeypatch):
    body = "".join(f"line {i} \u00e9\n" for i in range(40_000))
    page = w.fetch(f"https://{A}/", net(pages={A: answer(body, "text/plain; charset=utf-8")}))
    assert page["cut"] and sum(w._size(p["text"]) for p in page["parts"]) <= w.MAX_TEXT
    assert len(page["parts"]) > 10 and all(w._size(p["text"]) <= w.MAX_PART for p in page["parts"])
    assert text(page) == body[:len(text(page))]
    monkeypatch.setattr(w, "MAX_BODY", 100)
    page = w.fetch(f"https://{A}/", net(pages={A: answer("x" * 101, "text/plain")}))
    assert page["cut"] and text(page) == "x" * 100
    page = w.fetch(f"https://{A}/", net(pages={A: answer("x" * 100, "text/plain")}))
    assert not page["cut"]


@pytest.mark.parametrize("body, kind, want", [
    ("caf\u00e9".encode("latin-1"), "text/plain; charset=iso-8859-1", "caf\u00e9"),
    ("caf\u00e9".encode(), "text/plain", "caf\u00e9"),
    ("caf\u00e9".encode("utf-16"), "text/plain", "caf\u00e9"),
    ("\ufeffcaf\u00e9".encode(), "text/plain; charset=latin-1", "caf\u00e9"),
    (b"<meta charset='windows-1252'><p>caf\xe9</p>", "text/html", "caf\u00e9"),
    (b"caf\xe9", "text/plain", "caf\ufffd"),
    (b"cafe", "text/plain; charset=zlib_codec", "cafe"),
    (b"cafe", "text/plain; charset=no-such", "cafe"),
])
def test_the_charset_is_the_marks_the_headers_or_the_pages(body, kind, want):
    assert text(w.fetch(f"https://{A}/", net(pages={A: answer(body, kind)}))) == want


HTML = """<!doctype html><html><head><title> The  Title </title><style>STYLE</style></head><body>
<nav><a href="/nav">NAV</a></nav><script>SCRIPT</script><template>TEMPLATE</template>
<main><h1>Head</h1><p>Some <b>bold</b> text with <a href="/doc?a=1#x">a link</a>, <a href="https://other.example/p">another</a>
and <a href="http://127.0.0.1/x">a local one</a>, <a href="javascript:x()">a script</a>, <a href="#top">top</a>.</p>
<div hidden>HIDDEN</div><ul><li>one</li><li>two</li><li></li></ul><pre>  code
    more</pre><p>%s</p></main><footer>FOOTER</footer></body></html>""" % ("filler words " * 30)


def test_html_becomes_text_with_its_links():
    page = w.fetch(f"https://{A}/dir/", net(pages={A: answer(HTML)}))
    t = text(page)
    assert page["title"] == "The Title" and "# Head" in t and "Some bold text with [a link](/doc?a=1)" in t
    assert "[another](https://other.example/p)" in t and "a local one, a script, top." in t
    assert "- one\n- two\n  code\n    more" in t
    for gone in ("NAV", "SCRIPT", "STYLE", "TEMPLATE", "HIDDEN", "FOOTER", "127.0.0.1", "javascript"):
        assert gone not in t
    assert page["parts"][0]["links"] == [f"https://{A}/doc?a=1", "https://other.example/p"]


def test_a_part_has_only_the_links_it_shows():
    body = "".join(f"<p><a href='/p{i}'>page {i}</a> {'words ' * 40}</p>" for i in range(60))
    page = w.fetch(f"https://{A}/", net(pages={A: answer(body)}))
    assert len(page["parts"]) > 1
    for p in page["parts"]:
        assert all(f"]({u.removeprefix(f'https://{A}')})" in p["text"] for u in p["links"]) and p["links"]
    many = "".join(f"<a href='/p{i}'>{i}</a> " for i in range(w.MAX_LINKS + 50))
    page = w.fetch(f"https://{A}/", net(pages={A: answer(many)}))
    assert sum(len(p["links"]) for p in page["parts"]) == w.MAX_LINKS


def test_a_page_of_nothing_but_chrome_is_still_read():
    page = w.fetch(f"https://{A}/", net(pages={A: answer("<nav>only a menu</nav>")}))
    assert "only a menu" in text(page)
    assert w.fetch(f"https://{A}/", net(pages={A: answer("")}))["parts"] == [{"text": "", "links": []}]


def test_text_directions_and_control_characters_are_dropped():
    page = w.fetch(f"https://{A}/", net(pages={A: answer("a\x1b[31m\u202eb\x00c", "text/plain; charset=utf-8")}))
    assert text(page) == "a[31mbc"


def test_the_self_check_and_the_child():
    checks = w.self_check()
    assert all(checks.values()) and {"public", "rebinding", "own-network", "redirect:loopback", "name:nat64"} <= set(checks)
    child = [sys.executable, "-I", "-B", w.__file__]
    r = subprocess.run([*child, "--self-check"], env={}, capture_output=True, text=True, timeout=60)
    assert json.loads(r.stdout) == checks
    r = subprocess.run(child, input='{"url": "https://127.0.0.1/"}', env={}, capture_output=True, text=True, timeout=60)
    assert "IP address" in json.loads(r.stdout)["refused"] and not r.stderr


def test_the_self_check_sees_a_fetcher_that_connects_anywhere(monkeypatch):
    monkeypatch.setattr(w, "is_public", lambda a: True)
    bad = {k for k, v in w.self_check().items() if not v}
    assert {"name:loopback", "redirect:tailnet", "rebinding:redirect"} <= bad and "public" not in bad


def test_an_answer_shorter_than_it_says_is_no_page():
    for head in ("Content-Length: 100", "Transfer-Encoding: chunked"):
        body = "<p>PUBLIC</p>" if "Length" in head else "40\r\n<p>PUBLIC</p>"
        raw = f"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n{head}\r\n\r\n{body}".encode()
        with pytest.raises(w.Failed, match="broke off"):
            w.fetch(f"https://{A}/", net(pages={A: raw}))


def test_an_address_with_known_ends_is_taken_exactly():
    a = "https://docs.example.com/guide_"
    for text in (f"<{a}>", f"`{a}`", f'"{a}"', f"see [it]({a}).", f"[it]({a} \"title\")"):
        assert w.addresses(text) == [a], text
    assert w.addresses("[x](https://e.example.com/a_(b).)") == ["https://e.example.com/a_(b)."]
    assert w.addresses(f"see {a}, or") == [a[:-1]]
    assert set(w.addresses(f"see {a}, or", loose=True)) == {a[:-1], a, a + ","}
    b = "https://docs.example.com/author's-guide"
    for text in (f"<{b}>", f"`{b}`", f"'{b}'", f"('{b}').", f"[it]({b})", f"({b})", f"at {b}."):
        assert w.addresses(text) == [b], text
    assert w.addresses("[https://a.example.com/x](https://b.example.com/y)") == [
        "https://a.example.com/x", "https://b.example.com/y"]


def test_every_end_an_address_can_be_read_with_is_among_its_endings():
    import itertools
    around = [("", ""), ("<", ">"), ("`", "`"), ('"', '"'), ("'", "'"), ("](", ")"), ("(", ")"), ("[", "]"), ("", " x")]
    for tail in map("".join, itertools.product("a._)]'(", repeat=4)):
        url = "https://x.example.com/p" + tail
        own = set(w.addresses(f"see {url}#frag, or", loose=True)) | set(w.addresses(url, loose=True))
        for before, after in around:
            assert set(w.addresses(before + url + after)) <= own, (url, before)
    long = "https://x.example.com/p#" + "f" * 9000
    assert "https://x.example.com/p" in w.addresses(long, loose=True)


def test_only_a_links_own_address_is_listed_for_it():
    a = "https://docs.example.com/guide_"
    def links(body):
        return [x for p in w.read(body, "html", "https://docs.example.com/")[1] for x in p["links"]]
    assert links(f'<p>See <a href="{a}">https://docs.example.com/other</a> now.</p>') == [a]
    assert links("<p>at https://x.example.com/a<b>bc</b> now</p>") == ["https://x.example.com/abc"]
    assert links('<p>https://x.example.com/a<a href="/b">b</a></p>') == ["https://x.example.com/a",
                                                                         "https://docs.example.com/b"]
    # A line that is split over parts keeps the address whole.
    long = "y" * 1070 + " https://x.example.com/" + "z" * 40
    parts = w.read(long + " " + "k" * 9000, "text", "https://docs.example.com/")[1]
    assert [x for p in parts for x in p["links"]] == ["https://x.example.com/" + "z" * 40]


@pytest.mark.parametrize("split", [False, True])
def test_a_part_lists_only_the_addresses_it_shows_whole(split):
    a = "https://x.example.com/" + "z" * 300
    shown = f"{a[:60]}<b>{a[60:]}</b>" if split else a
    for before in range(w.MAX_PART - 400, w.MAX_PART + 40, 7):
        text = "<p>" + "word " * (before // 5) + "k" * (before % 5) + f" {shown} end</p>"
        parts = w.read(text, "html", "https://docs.example.com/")[1]
        assert [a in p["text"] for p in parts] == [p["links"] == [a] for p in parts] and sum(
            a in p["text"] for p in parts) == 1


def test_an_address_too_long_for_a_part_is_split_as_text():
    parts = w.read("https://x.example.com/#" + "\u4e2d" * 5000, "text", "https://docs.example.com/")[1]
    assert len(parts) > 1 and all(w._size(p["text"]) <= w.MAX_PART and p["links"] == [] for p in parts)


def test_links_before_the_main_part_dont_use_up_its_own():
    head = "".join(f"<a href='/n{i}'>n{i}</a> " for i in range(w.MAX_LINKS + 5))
    page = f"<div>{head}</div><main><p>{'text ' * 60}</p><a href='/in'>in</a></main>"
    assert w.read(page, "html", "https://docs.example.com/")[1][0]["links"] == ["https://docs.example.com/in"]


def test_the_process_ends_itself_in_time():
    code = "import sys, time; sys.path.insert(0, sys.argv[1]); import webfetch; webfetch._limit(0.3); time.sleep(60)"
    r = subprocess.run([sys.executable, "-c", code, os.path.dirname(w.__file__)], timeout=20)
    assert r.returncode == -signal.SIGALRM
