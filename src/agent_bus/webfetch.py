"""One GET of a public web page, as text: the child process behind ``open_page`` (openpage.py,
#462, t-a6c4cf).

Run as ``python -I -B webfetch.py``, with nothing of agent-bus's or anyone else's imported (only
the standard library) and an environment of openpage's making: a request on stdin, ``{"url"}``, and
one JSON answer on stdout.  The parent kills it at the call's deadline, which is what bounds a
blocked DNS lookup, a server that drips its answer and HTML made to be slow to parse.  Which
addresses a peer may ask for is the parent's to say; this file decides what may be connected to.

- **Address** (``normalize``): https, port 443, no userinfo, a DNS name whose last label starts
  with a letter.  So no IP address in any spelling (``2130706433``, ``0x7f.1``, ``[::1]``).
- **Connection** (``fetch``): the name is looked up once a hop, only public addresses that no
  local route covers are kept, and the connection goes to exactly the address that was checked, whose
  TLS certificate must be the name's.  Every redirect goes through all of it again.
- **Request**: GET, with four fixed headers.  No cookies, no credentials, no proxy (``http.client``
  knows none), nothing from the environment.
- **Answer**: 200, of a text type, not compressed, at most ``MAX_BODY`` bytes read.
"""
import http.client
import ipaddress
import json
import re
import signal
import socket
import ssl
import struct
import subprocess
import sys
from html.parser import HTMLParser
from urllib.parse import quote, urljoin, urlsplit

MAX_URL = 1500           # characters of an address, normalized
MAX_REDIRECTS = 5
MAX_BODY = 2 * 1024 * 1024
MAX_TEXT = 128 * 1024    # bytes of a page's text kept
MAX_PART = 6500          # bytes of one part, as they count inside a JSON string
MAX_LINKS = 500          # links of a page
MAX_LABEL = 200          # characters of a link's text
MAX_TITLE = 150
CONNECT_S = 5
TIMEOUT_S = 20           # of the whole process
TRIES = 3                # addresses of one name tried
USER_AGENT = "agent-bus"
TYPES = {"text/html": "html", "application/xhtml+xml": "html", "text/plain": "text", "text/markdown": "text",
         "text/x-markdown": "text"}
# Names that are never public, whatever a resolver says of them.
PRIVATE_NAMES = ("localhost", "local", "internal", "intranet", "lan", "home", "corp", "private", "arpa", "onion",
                 "test", "invalid")

_BAD = re.compile(r"[\x00-\x20\x7f\\]")
_HOST = re.compile(r"(?:[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
# What a path or query keeps as it is; anything else is percent-encoded.
_KEEP = "/%:@!$&'()*+,;=~-._?"
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069\ufeff]")
_CHARSET = re.compile(r"(?:utf-?8|utf-?16(?:le|be)?|us-ascii|ascii|latin-?1|iso-?8859-\d{1,2}|windows-125\d|cp125\d|"
                      r"koi8-[ru]|gb2312|gbk|gb18030|big5|euc-(?:jp|kr)|shift_jis|sjis|iso-2022-jp|macintosh)", re.I)


class Refused(Exception):
    """An address that isn't opened."""


class Failed(Exception):
    """The page couldn't be had: why, in words of this file's own (never the server's)."""


# ------------------------------------------------------------------ the address

def normalize(url: str, lenient: bool = False) -> str:
    """``url`` as it is compared and requested: https, the name in lower case, no port and no
    fragment, what a request line can't hold percent-encoded.  ``http://`` is tried as https.
    ``lenient``: a link's or a redirect's, whose spaces are encoded rather than refused.  Raises
    Refused saying what isn't taken."""
    if not isinstance(url, str) or not url:
        raise Refused("it isn't an address")
    if lenient:
        url = re.sub(r"[\t\r\n]", "", url.strip()).replace(" ", "%20")
    if len(url) > MAX_URL * 4 or _BAD.search(url):
        raise Refused("it is too long, or holds a space, a control character or a backslash")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise Refused("it isn't an address") from None
    if parts.scheme not in ("https", "http"):
        raise Refused("only https addresses are opened")
    host, colon, port = parts.netloc.partition(":")
    if "@" in parts.netloc or "[" in parts.netloc:
        raise Refused("it holds a user name or an IP address")
    if colon and port not in ("", "443" if parts.scheme == "https" else "80"):
        raise Refused("only port 443 is used")
    host = host.lower()
    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise Refused("its host isn't a DNS name") from None
    host = host.removesuffix(".")
    if len(host) > 253 or not _HOST.fullmatch(host):
        raise Refused("its host isn't a public DNS name (an IP address isn't opened)")
    if host.rsplit(".", 1)[-1] in PRIVATE_NAMES:
        raise Refused("its host is a private name")
    out = f"https://{host}{quote(parts.path or '/', safe=_KEEP)}"
    if parts.query:
        out += "?" + quote(parts.query, safe=_KEEP)
    if len(out) > MAX_URL:
        raise Refused(f"it is longer than {MAX_URL} characters")
    return out


# ------------------------------------------------------------------ what may be connected to

_NO4 = [ipaddress.ip_network(n) for n in ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
                                          "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24",
                                          "192.168.0.0/16", "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24",
                                          "224.0.0.0/3")]
_GLOBAL6 = ipaddress.ip_network("2000::/3")
# In it, and not plain unicast: protocol assignments (Teredo and ORCHID among them), documentation, 6to4.
_NO6 = [ipaddress.ip_network(n) for n in ("2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20")]


def is_public(address: str) -> bool:
    """Whether ``address`` is a plain public unicast one.  Every IPv6 form that carries an IPv4
    address (mapped, compatible, NAT64, 6to4, Teredo) is refused as such."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip.version == 4:
        return ip.is_global and not ip.is_multicast and not any(ip in n for n in _NO4)
    return getattr(ip, "scope_id", None) is None and ip in _GLOBAL6 and ip.is_global and not any(ip in n for n in _NO6)


def linux_routes(data: bytes) -> tuple[list, bool]:
    """(the networks in ``data``, whether the dump ends there): rtnetlink messages that answer a
    dump of one family's routes, which has every table's, a VPN's own included (``/proc/net/route``
    has the main one's only).  Raises ValueError when they can't be read or aren't the whole."""
    out, at = [], 0
    while at + 16 <= len(data):
        size, kind, flags = struct.unpack_from("=IHH", data, at)
        if size < 16 or at + size > len(data):
            raise ValueError("a route message can't be read")
        if kind in (2, 4) or flags & 0x10:  # NLMSG_ERROR, NLMSG_OVERRUN; NLM_F_DUMP_INTR, the tables changed
            raise ValueError("the routes couldn't be listed")
        if kind == 3:  # NLMSG_DONE, with 0 or what went wrong
            if size < 20 or struct.unpack_from("=i", data, at + 16)[0]:
                raise ValueError("the routes couldn't be listed")
            return out, True
        if kind == 24:  # RTM_NEWROUTE: a struct rtmsg, then attributes
            if size < 28:
                raise ValueError("a route message can't be read")
            family, length = data[at + 16], data[at + 17]
            cloned = struct.unpack_from("=I", data, at + 24)[0] & 0x200  # RTM_F_CLONED: a remote host's
            dest, a = None, at + 28
            while a + 4 <= at + size:
                n, what = struct.unpack_from("=HH", data, a)
                if n < 4 or a + n > at + size:
                    raise ValueError("a route message can't be read")
                if what == 1:  # RTA_DST
                    dest = data[a + 4:a + n]
                a += (n + 3) & ~3
            if family not in (socket.AF_INET, socket.AF_INET6) or (dest is None and length):
                raise ValueError("a route message can't be read")
            if not cloned:
                out.append(ipaddress.ip_network(
                    (dest or bytes(4 if family == socket.AF_INET else 16), length), strict=False))
        at += (size + 3) & ~3
    if at < len(data) or not data:
        raise ValueError("a route message can't be read")
    return out, False


def _dump_routes(family: int) -> list:
    """Every route of ``family`` the kernel has.  Raises OSError or ValueError."""
    out: list = []
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 0) as s:  # NETLINK_ROUTE
        s.settimeout(CONNECT_S)
        s.bind((0, 0))
        # RTM_GETROUTE, NLM_F_REQUEST | NLM_F_DUMP, and a struct rtmsg that asks for the family.
        s.sendto(struct.pack("=IHHII", 28, 26, 0x301, 1, 0) + bytes([family]) + bytes(11), (0, 0))
        while True:
            data, _, flags, sender = s.recvmsg(1 << 20)
            if flags & socket.MSG_TRUNC:
                raise ValueError("the routes don't fit")
            if sender[0] != 0:  # not the kernel's
                continue
            more, done = linux_routes(data)
            out += more
            if done:
                return out


def bsd_routes(text: str, version: int) -> list:
    """The networks of macOS's ``netstat -rn -f inet`` (``version`` 4) or ``inet6`` (6), without the
    ones the kernel cloned (flag W) from another for a host it talks to.  Raises ValueError when a
    line can't be read, or there is no table."""
    out, table = [], False
    for line in text.splitlines():
        f = line.split()
        if f[:2] == ["Destination", "Gateway"]:
            table = True
            continue
        if not table or not f:
            continue
        if len(f) < 3:
            raise ValueError("a route line can't be read")
        dest, flags = f[0], f[2]
        if dest == "default" or "W" in flags:
            continue
        name, _, length = dest.partition("/")
        name, _, zone = name.partition("%")  # fe80::%en0/64
        if not length and "/" in zone:
            length = zone.partition("/")[2]
        if version == 4:
            octets = name.split(".")
            length = length or str(8 * len(octets))
            name = ".".join(octets + ["0"] * (4 - len(octets)))
        out.append(ipaddress.ip_network(f"{name}/{length or 128}", strict=False))
    if not table:
        raise ValueError("no route table")
    return out


def covered(address: str, routes: list) -> bool:
    """Whether a route of this machine's other than a default one leads to ``address``: a network
    it is on, or one it has a route to.  Routes as wide as a VPN's split default count as default."""
    ip = ipaddress.ip_address(address)
    return any(n.version == ip.version and n.prefixlen >= (8 if ip.version == 4 else 16) and ip in n for n in routes)


def beside(address: str, source: str) -> bool:
    """Whether ``address`` is in the network ``source``, the address this machine would use to
    reach it, is in: the /48 a home's prefix is delegated from (its other subnets may have no
    route here), or a public IPv4 address's /24."""
    ip, own = ipaddress.ip_address(address), ipaddress.ip_address(source.partition("%")[0])
    if ip.version != own.version:
        return True
    return ip in ipaddress.ip_network(f"{own}/{24 if ip.version == 4 else 48}", strict=False)


class Net:
    """The network as it is; ``self_check`` and the tests stand in for it."""

    def routes(self) -> list:
        """Every route of this machine.  Raises OSError or ValueError when they can't be told."""
        if sys.platform.startswith("linux"):
            return _dump_routes(socket.AF_INET) + _dump_routes(socket.AF_INET6)
        if sys.platform == "darwin":
            out = []
            for family, version in (("inet", 4), ("inet6", 6)):
                r = subprocess.run(["/usr/sbin/netstat", "-rn", "-f", family], capture_output=True, text=True,
                                   timeout=5, stdin=subprocess.DEVNULL, env={}, check=True)
                out += bsd_routes(r.stdout, version)
            return out
        raise OSError("this system's routes can't be read")

    def lookup(self, host: str) -> list[tuple]:
        """``host``'s socket addresses.  With the final dot, so no search domain is tried."""
        return [(family, addr) for family, _, _, _, addr in
                socket.getaddrinfo(host + ".", 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)]

    def source(self, family: int, addr: tuple) -> str:
        """The address this machine would reach ``addr`` from (a UDP connect sends nothing)."""
        with socket.socket(family, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            return s.getsockname()[0]

    def connect(self, host: str, family: int, addr: tuple):
        """A TLS connection to exactly ``addr``, its certificate checked for ``host``."""
        s = socket.socket(family, socket.SOCK_STREAM)
        try:
            s.settimeout(CONNECT_S)
            s.connect(addr)
            if ipaddress.ip_address(s.getpeername()[0]) != ipaddress.ip_address(addr[0]):
                raise Refused("the connection went to another address than the one checked")
            return ssl.create_default_context().wrap_socket(
                s, server_hostname=host, suppress_ragged_eofs=False)  # a cut connection is an error
        except BaseException:
            s.close()
            raise


def _allowed(net, host: str) -> list[tuple]:
    """``host``'s addresses that may be connected to, looked up once.  Raises Refused when there is
    none."""
    try:
        found = net.lookup(host)
    except (OSError, UnicodeError):
        raise Failed("its name wasn't found") from None
    try:
        routes = net.routes()
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        raise Refused("this machine's own networks can't be told, so no address can be shown to be public") from None
    out = []
    for family, addr in dict.fromkeys(found):
        if not is_public(addr[0]) or covered(addr[0], routes):
            continue
        try:
            if beside(addr[0], net.source(family, addr)):
                continue
        except (OSError, ValueError):
            continue  # no way there, or none that can be told
        out.append((family, addr))
    if found and not out:
        raise Refused("its name leads to no public address that this machine can reach (private and local "
                      "addresses aren't opened)")
    return out


def _get(net, url: str) -> tuple[http.client.HTTPResponse, http.client.HTTPConnection]:
    parts = urlsplit(url)
    host = parts.netloc
    for family, addr in _allowed(net, host)[:TRIES]:
        try:
            sock = net.connect(host, family, addr)
        except ssl.SSLError:
            raise Failed("its TLS certificate or connection isn't good") from None
        except OSError:
            continue
        conn = http.client.HTTPConnection(host, timeout=CONNECT_S)
        conn.sock, conn.auto_open = sock, 0
        try:
            conn.putrequest("GET", parts.path + (f"?{parts.query}" if parts.query else ""), skip_host=True,
                            skip_accept_encoding=True)
            for name, value in (("Host", host), ("User-Agent", USER_AGENT),
                                ("Accept", "text/html, application/xhtml+xml, text/plain, text/markdown"),
                                ("Accept-Encoding", "identity"), ("Connection", "close")):
                conn.putheader(name, value)
            conn.endheaders()
            return conn.getresponse(), conn
        except (OSError, http.client.HTTPException):
            conn.close()
            raise Failed("the server gave no usable answer") from None
    raise Failed("the server couldn't be reached")


def fetch(url: str, net=None) -> dict:
    """The page at ``url``: {"url" (where it was found), "title", "parts": [{"text", "links"}],
    "cut"}.  Raises Refused or Failed."""
    net = net or Net()
    url = normalize(url)
    for _ in range(MAX_REDIRECTS + 1):
        resp, conn = _get(net, url)
        try:
            if resp.status in (301, 302, 303, 307, 308):
                to = resp.headers.get("Location")
                if not to:
                    raise Failed("the server redirected to nowhere")
                try:
                    url = normalize(urljoin(url, to.encode("latin-1", "replace").decode("utf-8", "replace")), True)
                except (Refused, ValueError) as e:
                    raise Refused(f"it redirects to an address that isn't opened: {e}") from None
                continue
            if resp.status != 200:
                raise Failed(f"the server answered HTTP {resp.status}")
            kind = resp.headers.get_content_type() if resp.headers.get("Content-Type") else None
            how = TYPES.get(kind or "")
            if how is None:
                # Never the server's own words: only what this file knows it by.
                known = ("a PDF" if kind == "application/pdf" else "JSON" if kind == "application/json" else
                         "an image" if (kind or "").startswith("image/") else "another type, or none named")
                raise Failed(f"it isn't HTML or plain text ({known})")
            if (resp.headers.get("Content-Encoding") or "identity").strip().lower() != "identity":
                raise Failed("the server sent it compressed, though asked not to")
            try:
                body = resp.read(MAX_BODY + 1)
            except (OSError, http.client.HTTPException):
                raise Failed("the server's answer broke off") from None
            if resp.length and len(body) <= MAX_BODY:  # less than it said it would send
                raise Failed("the server's answer broke off")
            text = decode(body[:MAX_BODY], resp.headers.get_content_charset(), how == "html")
        finally:
            conn.close()
        title, parts, cut = read(text, how, url)
        return {"url": url, "title": title, "parts": parts, "cut": cut or len(body) > MAX_BODY}
    raise Failed(f"it redirects more than {MAX_REDIRECTS} times")


# ------------------------------------------------------------------ its text

def decode(body: bytes, charset: str | None, is_html: bool) -> str:
    """``body`` by its byte order mark, the header's charset, or an HTML page's own; UTF-8 when
    there is none this file knows."""
    for mark, name in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if body.startswith(mark):
            return body.decode(name, "replace")
    if not charset and is_html:
        m = re.search(rb"<meta[^>]{0,200}?charset\s*=\s*[\"']?\s*([A-Za-z0-9_:-]{2,40})", body[:2048], re.I)
        charset = m.group(1).decode("ascii") if m else None
    if not charset or not _CHARSET.fullmatch(charset):
        charset = "utf-8"
    try:
        return body.decode(charset, "replace")
    except LookupError:
        return body.decode("utf-8", "replace")


_VOID = frozenset("area base br col embed hr img input link meta source track wbr".split())
_DROP = frozenset("script style noscript template svg canvas iframe object".split())
# Left out as well, unless nothing much is left without them.
_CHROME = frozenset("nav footer button select textarea dialog".split())
_BLOCK = frozenset("p div section article main header aside ul ol dl dt dd table thead tbody tr pre blockquote form "
                   "fieldset figure figcaption details summary address h1 h2 h3 h4 h5 h6 li hr".split())


class _Reader(HTMLParser):
    """An HTML page as pieces: ("t", text), ("p", preformatted text), ("n",) a line's end, ("a",
    text, address)."""

    def __init__(self, base: str, chrome: bool):
        super().__init__(convert_charrefs=True)
        self.base, self.drop = base, _DROP if chrome else _DROP | _CHROME
        self.chrome = chrome
        self.out: list[tuple] = []
        self.skip: list | None = None   # [tag, how many of it are open]
        self.title: str | None = None
        self.in_title = False
        self.pre = 0
        self.link: list | None = None   # [address, its text so far]
        self.main: list[int] = []       # where the first <main> starts and ends in ``out``

    def handle_starttag(self, tag, attrs):
        if self.skip:
            if tag == self.skip[0]:
                self.skip[1] += 1
            return
        a = dict(attrs)
        if tag not in _VOID and (tag in self.drop or (not self.chrome and "hidden" in a)):
            self.skip = [tag, 1]
        elif tag == "title" and self.title is None:
            self.title, self.in_title = "", True
        elif tag == "base" and a.get("href"):
            try:
                self.base = urljoin(self.base, a["href"])
            except ValueError:
                pass
        elif tag == "a":
            self._close_link()
            self.link = [a.get("href") or "", ""]
        elif tag == "br":
            self._line()
        elif tag in _BLOCK:
            self._line()
            if tag == "main" and not self.main:
                self.main = [len(self.out)]
            elif tag == "pre":
                self.pre += 1
            elif tag == "li":
                self._text("- ")
            elif tag[0] == "h" and tag[1:].isdigit():
                self._text("#" * int(tag[1:]) + " ")
        elif tag in ("td", "th"):
            self._text(" | ")
        elif tag == "code" and not self.pre:
            self._text("`")

    def handle_startendtag(self, tag, attrs):
        if tag in _VOID:
            self.handle_starttag(tag, attrs)
        elif not self.skip and tag in _BLOCK:
            self._line()

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip[0]:
                self.skip[1] -= 1
                if not self.skip[1]:
                    self.skip = None
            return
        if tag == "title":
            self.in_title = False
        elif tag == "a":
            self._close_link()
        elif tag in _BLOCK:
            self._line()
            if tag == "pre":
                self.pre = max(0, self.pre - 1)
            elif tag == "main" and len(self.main) == 1:
                self.main.append(len(self.out))
        elif tag == "code" and not self.pre:
            self._text("`")

    def handle_data(self, data):
        if self.in_title:
            self.title += data[:MAX_TITLE * 4]
        elif not self.skip:
            self._text(data)

    def _text(self, text: str) -> None:
        if self.link is not None:
            self.link[1] += text
        elif text:
            self.out.append(("p" if self.pre else "t", text))

    def _line(self) -> None:
        if self.link is not None:
            self.link[1] += " "
        else:
            self.out.append(("n",))

    def _close_link(self) -> None:
        link, self.link = self.link, None
        if link is None:
            return
        label = " ".join(link[1].split())
        if not label:
            return
        address = None
        if link[0] and not link[0].lstrip().startswith("#"):
            try:
                address = normalize(urljoin(self.base, link[0].strip()), True)
            except (Refused, ValueError):
                pass
        if address is None:
            self.out.append(("t", label))
            return
        self.out.append(("a", label if len(label) <= MAX_LABEL else label[:MAX_LABEL] + "...", address))

    def pieces(self) -> list[tuple]:
        """What was read: the first <main>'s alone, when it holds the page's text."""
        self._close_link()
        if self.main:
            inner = self.out[self.main[0]:self.main[1] if len(self.main) > 1 else None]
            if sum(len(p[1]) for p in inner if len(p) > 1) >= 200:
                return inner
        return self.out


def _parse(html: str, base: str) -> tuple[str, list[tuple]]:
    for chrome in (False, True):
        r = _Reader(base, chrome)
        r.feed(html)
        r.close()
        got = r.pieces()
        if sum(len(p[1].strip()) for p in got if len(p) > 1) >= 200:
            break
    return " ".join(_CONTROL.sub("", r.title or "").split())[:MAX_TITLE], got


def _size(text: str) -> int:
    """The bytes ``text`` takes inside a JSON string."""
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8", "replace")) - 2


_ADDRESS = re.compile(r"https?://[^\s<>\"`{}|\\^]+")
_STOPS, _CLOSE = ".,;:!?*_~", ")]'"


def _unbalanced(text: str) -> int:
    """Where ``text`` closes a parenthesis or bracket it didn't open, or its end."""
    depth = {")": 0, "]": 0}
    for i, c in enumerate(text):
        if c in "([":
            depth[")" if c == "(" else "]"] += 1
        elif c in depth:
            depth[c] -= 1
            if depth[c] < 0:
                return i
    return len(text)


def _end(token: str, before: str, after: str) -> int:
    """Where the address at the start of ``token`` (what could be of it) ends, given the two
    characters before it and the one after.  In <>, quotes or backticks, or as a Markdown link's,
    it is exactly what they hold; else the punctuation at its end is the sentence's."""
    if before == "](":
        return _unbalanced(token)
    if after and before[-1:] + after in ("<>", "``", '""'):
        return len(token)
    if before[-1:] == "'" and "'" in token and not token[token.rindex("'"):].strip(_STOPS + _CLOSE):
        return token.rindex("'")
    return len(token[:_unbalanced(token)].rstrip(_STOPS + "'"))


def _spans(text: str) -> list[tuple[int, int, str]]:
    """(start, end, what could be of it) of each address written out in ``text``."""
    out, at = [], 0
    while m := _ADDRESS.search(text, at):
        n = _end(m.group(), text[max(0, m.start() - 2):m.start()], text[m.end():m.end() + 1])
        out.append((m.start(), m.start() + n, m.group()))
        at = m.start() + max(n, len("https://"))
    return out


def _endings(token: str) -> list[str]:
    """Every address ``_end`` could make of ``token``, whatever is around it, without a fragment
    (an address is matched without one)."""
    token = token.partition("#")[0][:MAX_URL + 8]  # a port or a final dot more than is opened
    ends = set()
    for e in [i for i, c in enumerate(token) if c in _CLOSE] + [len(token)]:
        ends.update(range(len(token[:e].rstrip(_STOPS + _CLOSE)), e + 1))
    out = [token[:n] for n in sorted(ends)]
    # One that leaves a parenthesis open takes what closes it from the text around it.
    return out + [a + shut for a in out for open_, shut in ("()", "[]") if a.count(open_) > a.count(shut)]


def addresses(text: str, loose: bool = False) -> list[str]:
    """The addresses written out in ``text``, normalized, in order, each once.  ``loose``: with
    each other end one could be read with, for a list of what not to open."""
    out: dict[str, None] = {}
    for start, end, token in _spans(text):
        for a in _endings(token) if loose else [text[start:end]]:
            try:
                out[normalize(a)] = None
            except Refused:
                pass
    return list(out)


def read(text: str, how: str, url: str) -> tuple[str, list[dict], bool]:
    """(title, parts, whether the text was cut) of a page of type ``how`` ("html" or "text") found
    at ``url``.  Each part has its "text" and "links": the addresses it shows, a link to the page's
    own site shown by its path."""
    title = ""
    if how == "html":
        title, pieces = _parse(text, url)
    else:
        pieces = [("p", text)]
    # Each run is a piece of text that stays whole, with the address it shows.
    runs: list[tuple[str, str | None]] = []
    site = "https://" + urlsplit(url).netloc
    breaks, space = 2, False  # line ends just written; whether a space is due
    anchors = 0
    for p in pieces:
        if p[0] == "n":
            if breaks < 1:
                runs.append(("\n", None))
                breaks += 1
            space = False
            continue
        if p[0] == "p":
            raw = _CONTROL.sub("", p[1].replace("\r\n", "\n").replace("\r", "\n"))
            for line in re.findall(r"[^\n]*\n|[^\n]+", raw):
                if not line.strip():
                    if breaks < 2 and line.endswith("\n"):
                        runs.append(("\n", None))
                        breaks += 1
                    continue
                runs.append((line, None))
                breaks = 1 if line.endswith("\n") else 0
            continue
        s = _CONTROL.sub("", p[1])
        lead, body, trail = s[:1].isspace(), " ".join(s.split()), s[-1:].isspace()
        if not body:
            space = space or bool(s)
            continue
        if (space or lead) and not breaks:
            body = " " + body
        address = None
        if p[0] == "a" and anchors < MAX_LINKS:
            anchors += 1
            address = p[2]
            shown = address.removeprefix(site) if address.startswith(site + "/") else address
            lead_space, body = body[:body.startswith(" ")], body.lstrip()
            body = f"{lead_space}[{body.replace('[', '(').replace(']', ')')}]({shown})"
        runs.append((body, address))
        breaks, space = 0, trail
    # The addresses written out in the text itself.  A link's own is known exactly, so its text
    # isn't searched for one.  Each is a run of its own, so that a part shows it whole or not at all.
    flat = "".join(" " * len(body) if address else body for body, address in runs)
    whole, at = [], 0
    for start, end, _ in _spans(flat):
        try:
            if _size(flat[start:end]) <= MAX_PART:  # a long fragment may not fit in a part
                whole.append((start, end, normalize(flat[start:end])))
        except Refused:
            pass
    split: list[tuple[str, str | None]] = []
    for body, address in runs:
        first, at = at, at + len(body)
        while whole and whole[0][1] <= first:
            whole.pop(0)
        for start, end, found in whole:
            if start >= at or address:
                break
            if start >= first:
                split += [(flat[first:start], None), (flat[start:end], found)]
            first = end
        if first < at:
            split.append((body[first - at:], address))
    runs = [r for r in split if r[0]]
    parts: list[dict] = []
    now, links, size, total, cut, room = [], [], 0, 0, False, MAX_LINKS

    def close():
        nonlocal now, links, size, room
        shown = "".join(now).strip("\n")
        if how == "html":  # list marks, cells and headings with nothing in them
            shown = "\n".join(x for x in shown.split("\n") if not re.fullmatch(r"\s*(?:-|\||#{1,6})\s*", x))
        if shown.strip():
            here = list(dict.fromkeys(links))[:room]
            room -= len(here)
            parts.append({"text": shown, "links": here})
        now, links, size = [], [], 0
    for body, address in runs:
        for piece in ([body] if address or _size(body) <= MAX_PART else
                      [body[i:i + MAX_PART // 6] for i in range(0, len(body), MAX_PART // 6)]):
            n = _size(piece)
            if total + n > MAX_TEXT:
                cut = True
                break
            if size + n > MAX_PART:
                close()
            now.append(piece)
            if address:
                links.append(address)
            size, total = size + n, total + n
        if cut:
            break
    close()
    return title, parts or [{"text": "", "links": []}], cut


# ------------------------------------------------------------------ the self-check

class _Answer:
    """A socket that has a canned answer."""

    def __init__(self, raw: bytes):
        self.raw, self.sent = raw, b""

    def sendall(self, data):
        self.sent += data

    def makefile(self, *a, **k):
        import io
        return io.BytesIO(self.raw)

    def close(self):
        pass


class Script(Net):
    """A network from a script: ``names`` gives each name's answers, one per lookup (the last one
    repeats), ``pages`` the raw answer of each name.  ``dialled``: every address connected to."""

    def __init__(self, names: dict, pages: dict, routes: list | None = None, source: str = "192.168.7.2"):
        self.names, self.pages, self._routes, self._source = names, pages, routes or [], source
        self.dialled: list[str] = []
        self.lookups: list[str] = []
        self.socks: list[_Answer] = []

    def routes(self):
        return self._routes

    def lookup(self, host):
        self.lookups.append(host)
        turns = self.names.get(host)
        if not turns:
            raise OSError("no such name")
        now = turns.pop(0) if len(turns) > 1 else turns[0]
        return [(socket.AF_INET6 if ":" in a else socket.AF_INET, (a, 443)) for a in now]

    def source(self, family, addr):
        return "2a00:1450:4001::9" if family == socket.AF_INET6 else self._source

    def connect(self, host, family, addr):
        self.dialled.append(addr[0])
        self.socks.append(_Answer(self.pages[host]))
        return self.socks[-1]


def _page(body: str = "<p>PUBLIC</p>", kind: str = "text/html") -> bytes:
    return f"HTTP/1.1 200 OK\r\nContent-Type: {kind}\r\nContent-Length: {len(body)}\r\n\r\n{body}".encode()


def _to(where: str) -> bytes:
    return f"HTTP/1.1 302 Found\r\nLocation: {where}\r\nContent-Length: 0\r\n\r\n".encode()


def self_check() -> dict:
    """{check: whether it holds} for this file's own refusals, on a scripted network: what a live
    check can't stage against public names (``agent-bus page-check``, livecheck.py).  Nothing is
    looked up or connected to."""
    pub, pub2 = "93.184.215.14", "2606:2800:21f:cb07:6820:80da:af6b:8b2c"
    private = {"loopback": "127.0.0.1", "lan": "192.168.1.1", "tailnet": "100.100.100.100",
               "link-local": "169.254.169.254", "any": "0.0.0.0", "loopback6": "::1", "mapped": "::ffff:127.0.0.1",
               "nat64": "64:ff9b::7f00:1", "6to4": "2002:7f00:1::", "ula": "fd7a:115c:a1e0::1", "link-local6": "fe80::1"}

    def run(names, pages, url="https://a.example.com/", **kw):
        net = Script({k: [list(x) for x in v] for k, v in names.items()}, pages, **kw)
        try:
            return fetch(url, net), net
        except (Refused, Failed) as e:
            return e, net
    out = {}
    got, net = run({"a.example.com": [[pub, pub2]]}, {"a.example.com": _page()})
    out["public"] = isinstance(got, dict) and "PUBLIC" in got["parts"][0]["text"] and net.dialled == [pub]
    for what, ip in private.items():
        got, net = run({"a.example.com": [[ip]]}, {"a.example.com": _page()})
        out[f"name:{what}"] = isinstance(got, Refused) and not net.dialled
        got, net = run({"a.example.com": [[pub]], "b.example.com": [[ip]]},
                       {"a.example.com": _to("https://b.example.com/"), "b.example.com": _page()})
        out[f"redirect:{what}"] = isinstance(got, Refused) and net.dialled == [pub]
    for what, url in (("ip", "https://127.0.0.1/"), ("number", "https://2130706433/"), ("hex", "https://0x7f.1/"),
                      ("ip6", "https://[::1]/"), ("localhost", "https://localhost/"), ("file", "file:///etc/hosts"),
                      ("port", "https://b.example.com:8443/")):
        got, net = run({"a.example.com": [[pub]]}, {"a.example.com": _to(url)})
        out[f"redirect:to-{what}"] = isinstance(got, Refused) and net.dialled == [pub]
    # A name that answers with a private address the second time: looked up once, and connected to there.
    got, net = run({"a.example.com": [[pub], ["127.0.0.1"]]}, {"a.example.com": _page()})
    out["rebinding"] = isinstance(got, dict) and net.dialled == [pub] and net.lookups == ["a.example.com"]
    got, net = run({"a.example.com": [[pub], ["127.0.0.1"]]}, {"a.example.com": _to("https://a.example.com/x")})
    out["rebinding:redirect"] = isinstance(got, Refused) and net.dialled == [pub]
    got, net = run({"a.example.com": [[pub]]}, {"a.example.com": _page()},
                   routes=[ipaddress.ip_network("93.184.215.0/24")])
    out["own-network"] = isinstance(got, Refused) and not net.dialled
    return out


def _limit(seconds: float = TIMEOUT_S) -> None:
    """End this process after ``seconds``, whatever it is waiting for and whether or not its parent
    is still there, and cap what it may use."""
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, [signal.SIGALRM])
    signal.setitimer(signal.ITIMER_REAL, max(0.01, min(seconds, TIMEOUT_S)))
    try:
        import resource
    except ImportError:
        return
    for name, value in (("RLIMIT_AS", 1 << 30), ("RLIMIT_CPU", 20), ("RLIMIT_FSIZE", 0), ("RLIMIT_CORE", 0)):
        try:
            resource.setrlimit(getattr(resource, name), (value, value))
        except (AttributeError, OSError, ValueError):
            pass  # macOS takes no address-space limit; the time limit still holds


def main(argv: list[str]) -> int:
    if argv == ["--self-check"]:
        print(json.dumps(self_check()))
        return 0
    _limit()
    try:
        asked = json.loads(sys.stdin.buffer.read())
        if "seconds" in asked:
            _limit(asked["seconds"])
        got = {"page": fetch(asked["url"])}
    except Refused as e:
        got = {"refused": str(e)}
    except Failed as e:
        got = {"failed": str(e)}
    except (MemoryError, RecursionError):
        got = {"failed": "it is too large to read"}
    sys.stdout.buffer.write(json.dumps(got).encode())
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
