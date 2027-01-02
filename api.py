"""
Enhanced Prompt Editor — API routes
All /epe/ollama/* endpoints.
"""

import os
import uuid
import re
import json
import base64
import logging
import asyncio
import io
import shutil
import subprocess
import aiohttp
import socket
import ipaddress
import errno
import time
import functools
import threading

from concurrent.futures import ThreadPoolExecutor as _EpeThreadPool

from urllib.parse import urlparse

from aiohttp import web
from server import PromptServer
import folder_paths


# ── Import idempotency ───────────────────────────────────────────────────────
# `__init__.py` says out loud that the folder may be called anything. A user
# with the registry package AND a git clone imports api.py under TWO module
# names; a ComfyUI-Manager reload re-imports it a third time — measured per
# re-import: ~13 extra OS threads, one unclosed ClientSession, twelve
# duplicate route entries, and one extra on_cleanup + atexit each. The old
# handlers stay reachable through the router forever.
#
# One shared holder in `sys.modules` under a stable key. Any second import
# reuses the pools, and its @routes decorators become no-ops
# — the router already dispatches to the first import's handlers.
import sys as _epe_sys
import types as _epe_types

_EPE_HOLDER_KEY = "_epe_singleton_state_v1"

if _EPE_HOLDER_KEY in _epe_sys.modules:
    _EPE_HOLDER = _epe_sys.modules[_EPE_HOLDER_KEY]
else:
    _EPE_HOLDER = _epe_types.ModuleType(_EPE_HOLDER_KEY)
    _EPE_HOLDER._registered = False
    _epe_sys.modules[_EPE_HOLDER_KEY] = _EPE_HOLDER

_EPE_ALREADY_REGISTERED = bool(getattr(_EPE_HOLDER, "_registered", False))

# Any re-import is by definition a "we are running again" event — clear a
# stale shutdown flag left by a prior lifecycle. Without this, a test
# harness that recreates the app after firing on_cleanup, or any hot-reload
# orchestrator, would inherit the sticky flag and refuse every request
# permanently. In the normal case (process exits after on_cleanup) this
# reset never runs.
_EPE_HOLDER._epe_closing = False


def _epe_singleton(name, factory):
    """Return the holder's copy of `name`, creating with `factory()` the first
    time. Ensures pools and other stateful objects survive a re-import.

    If the parked value is a ThreadPoolExecutor that has already been shut
    down (a full `_epe_on_shutdown` fired before the re-import), rebuild
    it. Without this, a re-import after shutdown would return a dead pool
    and every subsequent submit would fail with "cannot schedule new
    futures after shutdown" — caught by _epe_guard as a 503, so the plugin
    at least degrades gracefully, but the user has no path back short of a
    process restart.
    """
    val = getattr(_EPE_HOLDER, name, None)
    if val is not None:
        # ThreadPoolExecutor's private `_shutdown` flag is what its own
        # `submit` checks. Cheap probe, and the only reliable indicator —
        # there is no public `is_shutdown()` on the class.
        #
        # NOT while closing. `_epe_on_shutdown` shuts these down deliberately;
        # rebuilding one afterwards hands out a fresh pool of live threads on
        # the way to process exit, and nothing will ever stop it.
        if getattr(val, "_shutdown", False):
            if getattr(_EPE_HOLDER, "_epe_closing", False):
                return val
            val = None
    if val is not None:
        return val
    val = factory()
    setattr(_EPE_HOLDER, name, val)
    # Remember every name we have ever handed out, so shutdown can find a
    # REBUILT pool too. _epe_on_shutdown used to iterate the module-level
    # globals, which still point at whatever the first import created.
    _names = getattr(_EPE_HOLDER, "_epe_singleton_names", None)
    if _names is None:
        _names = []
        _EPE_HOLDER._epe_singleton_names = _names
    if name not in _names:
        _names.append(name)
    return val


# ── Request hardening helpers ────────────────────────────────────────────────
# Universal defaults that close abuse paths without breaking normal setups.

_EPE_MAX_IMAGE_B64 = 50_000_000    # ~37 MB binary image
# What an INLINE base64 upload may be. This is a
# ceiling on a request body, which aiohttp's
# client_max_size already bounds far below 400 MB — so the old check could
# never fire, and it ran after the body had been read and decoded anyway.
_EPE_MAX_VIDEO_DATA_B64 = 32_000_000
# Frame extraction walks the container. `targets` is built from METADATA, so a
# file that understates itself put every target inside the first hundred frames
# and the loop then decoded the whole remainder for nothing. These two bound
# the walk from both ends: a declared duration past the first is refused, and
# the second is the backstop for a container that declares nothing at all.
_EPE_MAX_VIDEO_SECONDS = 900       # 15 minutes
_EPE_MAX_DECODE_FRAMES = 100_000


def _epe_resolved_ips(host: str):
    """Resolve a hostname to its IPs. Returns [] on failure."""
    try:
        infos = socket.getaddrinfo(host, None)
        return [ipaddress.ip_address(i[4][0]) for i in infos]
    except Exception:
        return []


_EPE_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _epe_ip_is_local_network(ip) -> bool:
    """An address Ollama could plausibly be on: loopback or a private LAN.

    An ALLOW-list, not a deny-list negated: widening a deny-list would silently
    widen what this accepts too.
    """
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    # Never these, whatever else they test as: `::` and `0.0.0.0` are both
    # is_private, and a multicast group is not a host.
    if ip.is_multicast or ip.is_unspecified:
        return False
    # The ALLOW conditions come first, and is_reserved is NOT among the
    # exclusions, because `ipaddress.ip_address("::1").is_reserved` is True.
    # Testing it first rejected IPv6 loopback — so on any dual-stack machine,
    # where `localhost` resolves to 127.0.0.1 AND ::1 and the caller requires
    # all() of them, the default http://localhost:11434 answered
    # "must point to localhost or a private-network address".
    return bool(ip.is_loopback or ip.is_private
                or (ip.version == 4 and ip in _EPE_CGNAT_NET))


# ── The Ollama destination allow-list ────────────────────────────────────
#
# Loopback needs no configuration. Anything else must be named explicitly, by
# someone with access to the machine, in the environment or in ComfyUI's user
# directory — never over HTTP, because a list a caller can add itself to is not
# a list.
_EPE_ALLOW_ENV = "EPE_OLLAMA_ALLOWED_HOSTS"
_EPE_DEFAULT_OLLAMA_PORT = 11434

# Cached after the first consult. `None` means "not read yet"; the lock stops
# two concurrent requests both seeding the file.
_EPE_ALLOW_CACHE = None
_EPE_ALLOW_LOCK = threading.Lock()

_EPE_CONFIG_README = (
    "Ollama running on another machine? Add each one as host:port in "
    "ollamaAllowedHosts below, then restart ComfyUI. "
    "Example: [\"192.168.1.50:11434\"]. "
    "Leave the list empty to allow only this computer. "
    "EPE never writes to this file again once it exists, so your edits are safe. "
    "Any key EPE does not recognise is ignored, so notes can live here too."
)


def _epe_config_path():
    """<ComfyUI user dir>/epe/config.json, or None if it cannot be located.

    NOT the node's own folder: `custom_nodes/EPE/` is replaced on every update,
    so a user's allow-list would silently vanish and present as "EPE stopped
    seeing my Ollama". The user directory is what survives an update.
    """
    try:
        base = folder_paths.get_user_directory()
        if not base:
            return None
        return os.path.join(base, "epe", "config.json")
    except Exception:
        return None


def _epe_norm_hostport(text, default_port=_EPE_DEFAULT_OLLAMA_PORT):
    """'HOST:PORT' -> 'host:port', or '' if it is not one.

    Accepts a bare host (the default Ollama port is assumed) and bracketed
    IPv6. Rejects anything carrying a scheme, path, credentials or query: an
    entry is a destination, not a URL, and quietly accepting a URL-shaped entry
    would mean the user thinks they listed something they did not.
    """
    try:
        s = str(text or "").strip().lower()
    except Exception:
        return ""
    if not s or "/" in s or "@" in s or "?" in s or "#" in s or "\\" in s:
        return ""
    host = s
    port = default_port
    if s.startswith("["):                       # [::1]:11434
        end = s.find("]")
        if end < 0:
            return ""
        host = s[1:end]
        rest = s[end + 1:]
        if rest:
            if not rest.startswith(":"):
                return ""
            port = rest[1:]
    elif s.count(":") == 1:                     # host:port
        host, port = s.split(":", 1)
    elif s.count(":") > 1:                      # bare IPv6, no brackets
        host = s
    if not host:
        return ""
    try:
        port = int(port)
    except Exception:
        return ""
    if not (0 < port < 65536):
        return ""
    return "%s:%d" % (host, port)


def _epe_seed_config(path):
    """Write the starter config if — and only if — it is not already there.

    Never at import: an `os.makedirs` against a dead mount blocks the whole
    ComfyUI start, which is why this is reached from the first consult and not
    from module scope. Failure is logged and ignored; loopback still works.
    """
    try:
        if os.path.exists(path):
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # x mode: if another process won the race between the exists() above
        # and here, theirs stands and ours raises rather than overwriting it.
        with io.open(path, "x", encoding="utf-8") as fh:
            json.dump({"_readme": _EPE_CONFIG_README,
                       "ollamaAllowedHosts": []}, fh, indent=2)
        logger.info("EPE: wrote starter config to %s", path)
    except FileExistsError:
        pass
    except Exception as exc:                                    # noqa: BLE001
        logger.info("EPE: could not write starter config to %s (%s) — "
                    "Ollama on this machine still works", path, exc)


def _epe_read_allowed_hosts():
    """The allow-list, as a set of 'host:port'. Loopback is not in it — that is
    handled by the address check and needs no configuration.

    NEVER FAILS OPEN. A malformed file, an unreadable directory or a garbage
    env var all leave the list EMPTY, which means loopback-only. It must not be
    possible to widen the allow-list by corrupting the file.
    """
    out = set()
    raw = ""
    try:
        raw = os.environ.get(_EPE_ALLOW_ENV, "") or ""
    except Exception:
        raw = ""
    for part in raw.replace(";", ",").split(","):
        hp = _epe_norm_hostport(part)
        if hp:
            out.add(hp)

    path = _epe_config_path()
    if path:
        _epe_seed_config(path)
        try:
            with io.open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                entries = data.get("ollamaAllowedHosts")
                # A string is a common hand-edit ("192.168.1.50:11434" instead
                # of a list). Accept it rather than silently ignoring the only
                # line the user wrote.
                if isinstance(entries, str):
                    entries = [entries]
                if isinstance(entries, list):
                    for e in entries:
                        hp = _epe_norm_hostport(e)
                        if hp:
                            out.add(hp)
                        elif e not in (None, ""):
                            logger.warning(
                                "EPE: ignoring unusable ollamaAllowedHosts entry %r "
                                "in %s — expected \"host:port\"", e, path)
            else:
                logger.warning("EPE: %s is not a JSON object — ignoring it", path)
        except FileNotFoundError:
            pass
        except Exception as exc:                                # noqa: BLE001
            logger.warning("EPE: could not read %s (%s) — allowing only this "
                           "machine", path, exc)
    return frozenset(out)


def _epe_allowed_ollama_hosts():
    global _EPE_ALLOW_CACHE
    if _EPE_ALLOW_CACHE is not None:
        return _EPE_ALLOW_CACHE
    with _EPE_ALLOW_LOCK:
        if _EPE_ALLOW_CACHE is None:
            _EPE_ALLOW_CACHE = _epe_read_allowed_hosts()
    return _EPE_ALLOW_CACHE


def _epe_allow_hint():
    """What to tell a user whose host was refused. Names the file AND the env
    var, because which one they will reach for depends on how they launch."""
    path = _epe_config_path() or "<ComfyUI>/user/epe/config.json"
    return ("EPE only reaches Ollama on this computer by default. To allow "
            "another machine, add it as \"host:port\" to ollamaAllowedHosts in "
            "%s (or set %s), then restart ComfyUI." % (path, _EPE_ALLOW_ENV))


def _epe_check_ollama_url(url: str) -> str:
    """Ollama must live on localhost, or on a host the machine's owner has
    explicitly allowed. Returns '' if OK, else an error message."""
    try:
        from urllib.parse import urlparse
        u = urlparse(url)
        if u.scheme not in ("http", "https"):
            return "ollamaUrl must be http(s)"
        ips = _epe_resolved_ips(u.hostname or "")
        if not ips:
            return "ollamaUrl host did not resolve"
        # NOT the media predicate negated. That one is a deny-list and has
        # been widened twice; every widening makes something newly ACCEPTABLE
        # here, which is the opposite of what was wanted — multicast became a
        # valid ollamaUrl target the moment it was added there.
        if not all(_epe_ip_is_local_network(ip) for ip in ips):
            return "ollamaUrl must point to localhost or a private-network address"
        # Link-local is 169.254.0.0/16 -- "private" by the test above, but it
        # is also where cloud metadata lives (169.254.169.254) and it is never
        # a real Ollama host.
        if any(ip.is_link_local for ip in ips):
            return "ollamaUrl must not point to a link-local address"
        # THE ALLOW-LIST. Everything above is a deny-list by range and lets any
        # LAN host through; this is the part that names destinations.
        #
        # Loopback needs no entry — it is this machine, which the caller can
        # already reach directly. Anything else must have been listed by
        # someone with access to the machine.
        #
        # NOTE THE ORDER: the range checks above still ran. The allow-list only
        # ever NARROWS — listing a public host does not buy a public fetch.
        if all(ip.is_loopback for ip in ips):
            return ""
        hostport = _epe_norm_hostport(
            "[%s]:%s" % (u.hostname, u.port) if (u.hostname or "").count(":") > 1
            else "%s:%s" % (u.hostname, u.port or _EPE_DEFAULT_OLLAMA_PORT))
        if hostport and hostport in _epe_allowed_ollama_hosts():
            return ""
        return _epe_allow_hint()
    except Exception:
        return "Invalid ollamaUrl"


def _epe_normalize_ollama_url(url: str) -> str:
    """Drop params, query and fragment from a user-supplied Ollama base URL.

    Endpoints are built by concatenation -- f"{base}/api/generate" -- so a base
    ending in '#' or '?x=' swallowed the suffix and let the request land on an
    arbitrary path of a private host. Keeping the path preserves reverse-proxy
    setups such as http://box:8080/ollama; dropping the rest closes the hole.
    """
    # `(url or "")` absorbs only FALSY wrong types — the `or {}` idiom the
    # coercion helpers exist to replace. `{"ollamaUrl": 1}` reached .strip()
    # here, OUTSIDE the try below, and escaped five handlers as a 500 while
    # every neighbouring field answered 400.
    raw = _epe_s(url).strip()
    try:
        from urllib.parse import urlparse, urlunparse
        u = urlparse(raw)
        if not u.scheme or not u.netloc:
            return raw.rstrip("/")
        # Reconstruct netloc from hostname + port only. `u.netloc` preserves
        # `user:pass@` — the SSRF guards use `u.hostname` and don't see it,
        # but the eventual `f"{base}/api/generate"` sends those credentials
        # as HTTP Basic Auth to Ollama, which will log them. Ollama does
        # not use auth, so this is always garbage the user pasted in by
        # mistake. Stripping is safe and prevents a credential leak into
        # whichever machine's log file the server writes to.
        #
        # IPv6: u.hostname strips the brackets from [::1] and returns "::1".
        # Reassembling as "::1:11434" is ambiguous (three colons) and every
        # HTTP client and re-parse will reject it. Put the brackets back
        # when the hostname contains a colon.
        _host = u.hostname or ""
        if ":" in _host:
            _host = "[" + _host + "]"
        _netloc = _host
        if u.port is not None:
            _netloc = "{0}:{1}".format(_host, u.port)
        return urlunparse((u.scheme, _netloc, u.path, "", "", "")).rstrip("/")
    except Exception:
        return raw.rstrip("/")


# ── Bounded reads ────────────────────────────────────────────────────────────
# Nothing here trusts Content-Length: aiohttp decompresses transparently, so a
# small gzip response can expand without limit. Count what is actually handed
# to us and stop.
_EPE_MAX_FETCH_BYTES = 64 * 1024 * 1024    # a reply, into RAM
# json.loads is one C call and holds the GIL, so the pool does NOT protect the
# event loop from a large document — a 16 MB JSON freezes it 0.7 s, a 32 MB
# one 2.4 s. Every real Ollama reply is well under 1 MB; this leaves ample
# headroom and caps the worst freeze near 0.4 s.
_EPE_MAX_JSON_BYTES  = 8  * 1024 * 1024    # decompressed JSON
_EPE_MAX_VIDEO_BYTES = 512 * 1024 * 1024   # an uploaded video, decoded


def _epe_strip_think(s, _open="<think>", _close="</think>"):
    """Remove <think>...</think> spans in ONE linear pass.

    `re.sub(r"<think>.*?</think>", "", s, flags=re.DOTALL)` is QUADRATIC when
    the tags are unbalanced: `.*?` rescans to the end of the string from every
    opening tag. Measured: 7 KB 0.035s, 14 KB 0.144s, 28 KB 0.547s,
    56 KB 2.208s — 4x per doubling. This runs on ComfyUI's own event loop over
    an Ollama reply whose size nothing caps, so 224 KB is ~34 seconds with the
    entire UI and job queue frozen.

    str.find is linear and cannot backtrack. Accepts exactly what the regex
    accepted, including leaving an unclosed opener (and everything after it)
    in place, which is what the non-greedy pattern did.
    """
    if not s or _open not in s:
        return s
    out = []
    i, n = 0, len(s)
    while i < n:
        a = s.find(_open, i)
        if a < 0:
            out.append(s[i:])
            break
        b = s.find(_close, a + len(_open))
        if b < 0:
            # No closer: the non-greedy pattern matched nothing from here, so
            # the opener and the rest of the string survive untouched.
            out.append(s[i:])
            break
        out.append(s[i:a])
        i = b + len(_close)
    return "".join(out)


def _epe_first_think_body(s, _open="<think>", _close="</think>"):
    """Body of the FIRST complete <think> span, or "".

    Stands in for `re.search(r"<think>(.*?)</think>", ...)`, which has the same
    quadratic shape as the sub above. First, not last — that is what re.search
    did, and this is a fallback for a degenerate reply, not a place to change
    behaviour.
    """
    if not s:
        return ""
    a = s.find(_open)
    if a < 0:
        return ""
    b = s.find(_close, a + len(_open))
    if b < 0:
        return ""
    return s[a + len(_open):b]


# ── Upstream shape coercions ────────────────────────────────────────────────
# The `or {}` / `or []` idiom these replace only absorbs the FALSY wrong types.
# `"metadata": "none"` and `"meta": "n/a"` are truthy, sail through it, and
# raise AttributeError on the next .get() — out of the handler, as a bare 500.
# _epe_json_capped also returns None for a 200 with an empty body, which is the
# single most common shape nobody guarded against.


async def _epe_json_object(request):
    """The request body as a dict, or None.

    Two failure shapes, one answer. request.json() raises json.JSONDecodeError
    for a body that is not JSON at all, and returns whatever it decoded
    otherwise — so `[]`, `"hi"`, `3` and `null` reached the first `body.get()`
    and raised AttributeError. Both landed in the handler's generic tail as
    HTTP 500 "Internal error — see the ComfyUI server log", with a traceback in
    the log, for a request that was simply malformed.

    ONLY ValueError is absorbed. json.JSONDecodeError and UnicodeDecodeError
    are both ValueError, and both mean "these bytes are not a JSON document" —
    which is the caller's problem and belongs in a 400. Anything else raised
    while reading the request is a real failure and is left to propagate, so
    the handler's own tail still reports it as the 500 it is rather than
    blaming the user for a bug on this side.
    """
    try:
        body = await request.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _epe_d(v):
    """A dict, or an empty one."""
    return v if isinstance(v, dict) else {}


def _epe_l(v):
    """A list, or an empty one."""
    return v if isinstance(v, list) else []


def _epe_s(v):
    """A str, or "". Deliberately NOT str(v): a numeric "url" is not a URL and
    a list of description blocks is not a description — turning them into
    "12345" or "['a', 'b']" would put nonsense on screen instead of nothing."""
    return v if isinstance(v, str) else ""


def _epe_upstream_reason(exc, what="The service"):
    """(safe message, HTTP status) for a failure talking to somebody else.

    Nothing derived from the exception's text reaches the caller. See the
    header of this patch for what used to: hosts, ports, OS error strings and
    absolute server paths, rendered in the browser.
    """
    if isinstance(exc, _EpeTooLarge):
        # Our own wording, and specifically a 413 — not a 500 or a 502.
        return str(exc), 413
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return f"{what} took too long to respond.", 504
    return f"{what} could not be reached.", 502


def _epe_upstream_error(where, exc, what="The service"):
    """_epe_upstream_reason as a response, with the detail logged instead."""
    logger.warning("%s: %s: %s", where, type(exc).__name__, exc)
    msg, status = _epe_upstream_reason(exc, what)
    return web.json_response({"error": msg}, status=status)


def _epe_message_content(data):
    """content of an Ollama /api/chat reply, or "".

    `data.get("message", {}).get("content", "").strip()` assumed three things
    at once: that the body decoded to a dict, that "message" is a dict, and
    that "content" is a str. _epe_json_capped returns None for an empty body
    and whatever type the JSON was otherwise, so an Ollama that answers 200
    with `null`, a list, or `{"message": "text"}` raised AttributeError out of
    the handler as a generic 500.
    """
    if not isinstance(data, dict):
        return ""
    msg = data.get("message")
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    return content.strip() if isinstance(content, str) else ""


class _EpeAvMissing(Exception):
    """PyAV is not installed — video decode is unavailable."""


class _EpeTooLarge(Exception):
    """A remote response exceeded the byte budget for its route."""


async def _epe_read_capped(resp, limit=_EPE_MAX_FETCH_BYTES):
    """resp.read() with a ceiling. Raises _EpeTooLarge past the limit."""
    chunks, total = [], 0
    async for chunk in resp.content.iter_chunked(65536):
        total += len(chunk)
        if total > limit:
            raise _EpeTooLarge(f"remote response exceeded {limit // (1024*1024)} MB")
        chunks.append(chunk)
    return b"".join(chunks)


_EPE_MAX_TEXT_DIAG = 64 * 1024       # diagnostic text only — see below


async def _epe_text_capped(resp, limit=_EPE_MAX_TEXT_DIAG):
    """resp.text() with a ceiling.

    Same reasoning as _epe_json_capped: aiohttp decompresses transparently and
    these sessions ask for gzip, so a small reply on the wire can inflate to
    gigabytes in memory. Every caller of this only wants the first couple of
    hundred characters for a log line or an error message, and one of them was
    measured turning a 1.17 MB gzipped 503 body into 1,200 MB resident and
    14.6 seconds of frozen event loop.

    TRUNCATES, and does not raise. Every caller here wants a short string for
    a log line or an error message, so turning an oversized error body into a
    second error would replace a useful diagnostic with a useless one. Reading
    stops at the limit; the rest of the body is simply never pulled off the
    socket.
    """
    chunks, total = [], 0
    async for chunk in resp.content.iter_chunked(8192):
        chunks.append(chunk)
        total += len(chunk)
        if total >= limit:
            break
    raw = b"".join(chunks)[:limit]
    if not raw:
        return ""
    try:
        enc = resp.get_encoding() or "utf-8"
    except Exception:
        enc = "utf-8"
    return raw.decode(enc, "replace")


async def _epe_json_capped(resp, limit=_EPE_MAX_JSON_BYTES):
    """resp.json() with a ceiling, for JSON from a PUBLIC host.

    aiohttp decompresses transparently and these sessions ask for gzip, so a
    few-MB reply can inflate to gigabytes inside resp.json() — decoded on the
    event loop, in ComfyUI's own process. The download paths were capped from
    the start; the JSON paths were not. json.loads runs in the pool for the
    same reason: a large document is real CPU time on the loop.
    """
    raw = await _epe_read_capped(resp, limit)
    if not raw:
        return None

    def _decode(_b=raw):
        # utf-8 decode AND json.loads: both are real CPU time on a 32 MB
        # document, and moving only the parse left the decode on the loop.
        return json.loads(_b.decode("utf-8", "replace"))

    try:
        # The buffer goes in a HOLDER the coroutine can empty, not straight
        # into the closure.
        #
        # ThreadPoolExecutor's work queue is a SimpleQueue and is unbounded,
        # and Future.cancel() only marks the future — it does not drop the
        # queued _WorkItem or its references. So a client that disconnects
        # while its decode is queued behind a long job leaves up to 32 MB
        # pinned until a worker gets to it. Measured: six abandoned
        # extract-workflow requests held 250 MB after every client had gone,
        # released only when four wedged video decodes finished.
        _hold = [raw]

        def _decode_held():
            _b = _hold.pop() if _hold else b""
            return json.loads(_b.decode("utf-8", "replace"))

        try:
            return await asyncio.get_running_loop().run_in_executor(
                _EPE_POOL, _decode_held)
        finally:
            # Runs on cancellation too, which is the whole point.
            del _hold[:]
    except RecursionError:
        # A subclass of RuntimeError, and NOT a shutdown: deeply nested input
        # (a few KB of "[" is enough). Re-running it inline would block the
        # loop and fail the same way, so refuse it here.
        raise _EpeTooLarge("remote JSON is nested too deeply")
    except RuntimeError:
        # Pool shutting down — decode inline rather than fail the request.
        return _decode()


# ── DNS rebinding ────────────────────────────────────────────────────────────
from aiohttp.abc import AbstractResolver as _EpeAbstractResolver


class _EpeOllamaResolver(_EpeAbstractResolver):
    """Connect-time address check for the Ollama base URL.

    Ollama is expected on loopback or the user's own network, so here it is a
    PUBLIC address that gets refused. _epe_check_ollama_url runs before the
    request and aiohttp then resolved the name again at connect time, leaving
    a DNS-rebinding window: a short-TTL name
    answers 127.0.0.1 for the check and an attacker's address for the
    connection, and the user's prompt is POSTed to it.

    Literal IPs never reach a resolver — aiohttp short-circuits those — but the
    pre-check already covers them.
    """

    async def resolve(self, host, port=0, family=socket.AF_INET):
        loop = asyncio.get_running_loop()
        # loop.getaddrinfo dispatches to asyncio's DEFAULT executor — the
        # pool this module deliberately moved its DNS work off. Do the
        # lookup in EPE's own DNS pool instead.
        infos = await _epe_getaddrinfo_gated(host, port, family)
        out = []
        for fam, _type, proto, _canon, sockaddr in infos:
            ip_str = sockaddr[0]
            try:
                ip = ipaddress.ip_address(ip_str)
            except ValueError:
                raise OSError(errno.EHOSTUNREACH,
                              f"unresolvable address for {host}")
            # Same two rules as _epe_check_ollama_url: local only, and never
            # link-local (169.254.169.254 is cloud metadata, not Ollama).
            if not _epe_ip_is_local_network(ip) or ip.is_link_local:
                raise OSError(errno.EHOSTUNREACH,
                              f"blocked non-local address {ip_str} for {host}")
            out.append({"hostname": host, "host": ip_str, "port": sockaddr[1],
                        "family": fam, "proto": proto,
                        "flags": socket.AI_NUMERICHOST})
        return out

    async def close(self):
        return None


_EPE_OLLAMA_RESOLVER = None


def _epe_ollama_session(**kwargs):
    """ClientSession for the user's Ollama base URL: refuses at connect time to
    reach anything outside loopback / the private network."""
    global _EPE_OLLAMA_RESOLVER
    if _EPE_OLLAMA_RESOLVER is None:
        _EPE_OLLAMA_RESOLVER = _EpeOllamaResolver()
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(resolver=_EPE_OLLAMA_RESOLVER,
                                       limit_per_host=6),
        **kwargs)


logger = logging.getLogger("EPE")

# EPE's own thread pools. Every run_in_executor call here used to go to the
# loop's DEFAULT pool, which is the one ComfyUI runs its own blocking work in.
# Two of them, because the work is not alike: socket.getaddrinfo cannot be
# cancelled and can sit for the OS resolver timeout, so a handful of hostile
# hostnames sharing a pool with the video decodes wedged every EPE route —
# including the localhost Ollama check, whose first statement is a name check.
# Parked on _EPE_HOLDER so a re-import (registry + clone, or manager reload)
# reuses these instead of piling on ~13 more OS threads each time.
_EPE_DNS_POOL  = _epe_singleton(
    "_EPE_DNS_POOL",
    lambda: _EpeThreadPool(max_workers=16, thread_name_prefix="epe-dns"))
_EPE_POOL      = _epe_singleton(
    "_EPE_POOL",
    lambda: _EpeThreadPool(max_workers=4, thread_name_prefix="epe-work"))
# A third, for filesystem calls against the user's image directory. That
# directory can be a network share, where mkdir/unlink block for the mount
# timeout and cannot be cancelled. It does not belong in _EPE_POOL (four
# wedged workers stop every download and decode) and it does not belong in
# _EPE_DNS_POOL either, which is the executor behind every connect-time
# getaddrinfo — wedging that stops every route in the plugin, not just these.
_EPE_FS_POOL   = _epe_singleton(
    "_EPE_FS_POOL",
    lambda: _EpeThreadPool(max_workers=4, thread_name_prefix="epe-fs"))

# ---- Bounded name checks ---------------------------------------------------
# Splitting the pools above stopped a hostile hostname wedging the video
# decodes and the filesystem writes. It did not stop it wedging the DNS pool
# itself. socket.getaddrinfo cannot be cancelled: a name whose nameserver
# silently drops packets holds its worker for the OS resolver timeout — tens of
# seconds — whatever the caller does. Sixteen such names filled all sixteen
# workers and every EPE route stopped, INCLUDING the localhost Ollama check,
# whose first statement is a name check that the OS cache would have answered
# in microseconds. The call sites had no timeout at all, so they queued behind a wedge that was
# never going to clear.
#
# Two halves, and both are needed:
#   * asyncio.wait_for frees the CALLER. It cannot free the worker, so on its
#     own it leaves the pool exactly as full one request later.
#   * the in-flight gate is what stops the next request queueing behind threads
#     that are not coming back.
#
# Both kinds of lookup count against the same total, and the connect-time one
# is allowed a HIGHER ceiling than the pre-checks. That is what makes "the
# checks cannot starve the connections they just approved" true rather than
# merely intended: three slots exist that a pre-check can never occupy, and
# one worker of the sixteen is never handed out at all.
#
# The first version of this gated only the pre-checks and left a comment
# claiming the reserve existed. It did not: _EpeOllamaResolver.resolve
# submitted getaddrinfo to this pool with no
# timeout and no gate, so a hostname that answers once and then blackholes
# filled all sixteen workers through the CONNECTOR while the counter read
# zero. aiohttp's ClientTimeout does not help — it cancels the await, and
# getaddrinfo keeps the worker, which is the premise this pool split rests on.
_EPE_DNS_TIMEOUT      = 8.0   # seconds one name lookup may take
_EPE_DNS_MAX_INFLIGHT = 12    # ceiling for the PRE-CHECKS
_EPE_DNS_MAX_CONNECT  = 15    # ceiling for CONNECT-TIME lookups
_EPE_DNS_INFLIGHT     = 0     # currently inside getaddrinfo, both kinds


async def _epe_dns_check(fn, url, timeout=_EPE_DNS_TIMEOUT):
    """Run a URL name-check in the DNS pool, bounded and gated.

    Returns the check's own message — '' when the URL is acceptable — or a
    rejection message when the pool is saturated. Raises asyncio.TimeoutError
    past `timeout`, so a caller holding a chain budget can report a timeout as
    a timeout rather than as a rejected URL.
    """
    global _EPE_DNS_INFLIGHT
    if _EPE_DNS_INFLIGHT >= _EPE_DNS_MAX_INFLIGHT:
        # Fail CLOSED, and now. Running the check inline instead would be the
        # event-loop stall this pool exists to prevent, and queueing for a
        # worker is how one bad hostname took the whole plugin down.
        return ("name resolution is busy — one or more hosts are not "
                "responding; try again in a moment")
    loop = asyncio.get_running_loop()
    # Increment BEFORE submitting the future. Otherwise a submit failure —
    # or a done-callback that runs synchronously (unusual but permitted by
    # asyncio) — could fire `_release` and drive the counter negative.
    _EPE_DNS_INFLIGHT += 1

    def _release(_f):
        global _EPE_DNS_INFLIGHT
        _EPE_DNS_INFLIGHT -= 1

    try:
        fut = loop.run_in_executor(_EPE_DNS_POOL, fn, url)
        fut.add_done_callback(_release)
    except Exception:
        _EPE_DNS_INFLIGHT -= 1
        raise
    # shield, so the timeout cancels the WAIT and not the future. Cancelling
    # the future would fire _release at once while the worker is still stuck
    # inside getaddrinfo, and the gate would stop counting a thread it still
    # holds — which is the whole bug, reintroduced by the fix for it.
    return await asyncio.wait_for(asyncio.shield(fut), timeout)


async def _epe_getaddrinfo_gated(host, port, family):
    """socket.getaddrinfo in the DNS pool, bounded and gated.

    The connect-time twin of _epe_dns_check, for the Ollama resolver. Raises
    OSError(EHOSTUNREACH) — which is what aiohttp's connector expects — when
    the pool is saturated or the lookup outlives its budget.
    """
    global _EPE_DNS_INFLIGHT
    if _EPE_DNS_INFLIGHT >= _EPE_DNS_MAX_CONNECT:
        raise OSError(errno.EHOSTUNREACH,
                      f"name resolution is busy; refusing to look up {host}")
    loop = asyncio.get_running_loop()
    # Increment BEFORE submitting — same reason as _epe_dns_check above.
    _EPE_DNS_INFLIGHT += 1

    def _release(_f):
        global _EPE_DNS_INFLIGHT
        _EPE_DNS_INFLIGHT -= 1
        # getaddrinfo raises for an unknown host, and on the timeout path
        # below nobody is left awaiting this future. Retrieve it here so it
        # does not surface as "exception was never retrieved".
        if not _f.cancelled():
            try:
                _f.exception()
            except Exception:
                pass

    try:
        fut = loop.run_in_executor(
            _EPE_DNS_POOL,
            functools.partial(socket.getaddrinfo, host, port, family=family,
                              type=socket.SOCK_STREAM,
                              flags=socket.AI_ADDRCONFIG))
        fut.add_done_callback(_release)
    except Exception:
        _EPE_DNS_INFLIGHT -= 1
        raise
    try:
        # shield, for the same reason _epe_dns_check does: the timeout must
        # cancel the WAIT, not the future, or _release fires while the worker
        # is still stuck inside getaddrinfo and the gate stops counting a
        # thread it still holds.
        return await asyncio.wait_for(asyncio.shield(fut), _EPE_DNS_TIMEOUT)
    except asyncio.TimeoutError:
        raise OSError(errno.EHOSTUNREACH,
                      f"name resolution for {host} timed out")


async def _epe_dns_check_msg(fn, url, timeout=_EPE_DNS_TIMEOUT):
    """_epe_dns_check with the timeout expressed as a rejection message.

    Every handler below wants one string it can put in a 400.
    """
    try:
        return await _epe_dns_check(fn, url, timeout)
    except asyncio.TimeoutError:
        return "URL host did not resolve in time"


_EPE_TMP_SUBDIR = "epe_tmp"
# The EXACT shape of every name this module stages, and the only shape the
# sweep will unlink: f"epe_{kind}_{uuid.uuid4().hex[:12]}.mp4". Only the
# video-file route (`vf`) still stages files; `v2p` and `frame` came from
# routes since removed, and stay here so their leftovers are still swept.
#
# The sweep used to match `name.startswith(("epe_v2p_", "epe_frame_",
# "epe_vf_"))`. The input directory is the user's own image library — on this
# install it is the folder every render is saved into — so a photo named
# `epe_frame_beach_2019.jpg` was unlinked at import, with no recycle bin, no
# log line and no way to tell what had happened. A prefix is not proof of
# authorship; a 12-hex uuid and a fixed extension are close enough to it.
# \Z, not $. Python's `$` also matches immediately before a trailing
# newline, and a POSIX filename may contain one — so "epe_v2p_<hex>.mp4\n",
# a file this module never wrote, matched and was deleted. Its basename then
# went into logger.info unescaped, putting a raw newline in ComfyUI's log.
_EPE_STAGED_NAME_RE = re.compile(r"^epe_(?:v2p|frame|vf)_[0-9a-f]{12}\.mp4\Z")


def _epe_tmp_dir():
    """The per-plugin scratch directory inside ComfyUI's input directory.

    Every staged video (epe_vf_) is written here rather
    than into the input directory root. Two things follow from that: an
    unremovable orphan is confined to a folder EPE owns and can sweep on the
    next import, and the orphan does not appear in ComfyUI's LoadImage picker
    (which scans the input directory root, not this subdirectory).

    The directory is created on demand by each handler's existing
    `os.makedirs` — no import-time filesystem touch, so a dead mount here
    cannot delay ComfyUI startup.
    """
    return os.path.join(folder_paths.get_input_directory(), _EPE_TMP_SUBDIR)


def _epe_is_reparse_point(path):
    """True for a symlink OR a Windows junction/mount point.

    `os.path.islink` is not enough on Windows: CPython sets S_IFLNK only for
    IO_REPARSE_TAG_SYMLINK, and a junction (`mklink /J`) carries
    IO_REPARSE_TAG_MOUNT_POINT — which is exactly why 3.12 had to add
    `os.path.isjunction`. `os.path.isdir` and `os.listdir` both follow a
    junction, so without this an `epe_tmp` junction pointed at a photo folder
    would have been enumerated and swept.

    st_file_attributes exists only on Windows; FILE_ATTRIBUTE_REPARSE_POINT
    is 0x400 and is spelled out rather than imported so this keeps working on
    a Python without `stat.FILE_ATTRIBUTE_REPARSE_POINT`.
    """
    try:
        if os.path.islink(path):
            return True
        _attrs = getattr(os.lstat(path), "st_file_attributes", None)
        return bool(_attrs is not None and (_attrs & 0x400))
    except (FileNotFoundError, NotADirectoryError):
        # Simply not there. `epe_tmp/` is created on demand, so this is the
        # ordinary state of a fresh install — and answering True made the
        # sweep log "epe_tmp is a link, remove it if unintentional" about a
        # directory that has never existed. Nothing to refuse.
        return False
    except OSError:
        # Present but unreadable: not provably ours, so off-limits.
        return True


def _epe_sweep_tmp_dir():
    """Delete every file left in epe_tmp/ from a previous run.

    Runs at import time. Anything here is by definition orphaned — the
    request that wrote it is not running now. The 5-retry unlink in
    `_epe_run_then_unlink` is the best-effort path for the *running* case;
    this sweep is what catches the AV/Windows edge — an anti-virus handle
    lingering past the last retry, a hard crash, a `SIGKILL` — that the
    retry loop cannot cover.

    Old-style orphans in the input directory root (from pre-1.0.20 builds
    that staged there directly) are also swept, one release long.

    ONLY names matching `_EPE_STAGED_NAME_RE` are ever unlinked — the full
    `epe_<kind>_<12 hex>.mp4` shape this module writes, not a bare prefix —
    and only when the path is a real file rather than a link. The input
    directory is the user's image library; a sweep that runs at import,
    deletes without asking and logs nothing is the last place to be
    approximate about which files are ours.
    """
    try:
        input_dir = folder_paths.get_input_directory()
    except Exception:
        return
    _removed = []

    def _sweep_one(directory, name):
        """Unlink `name` in `directory` only if EPE can prove it wrote it."""
        # Name shape first — cheapest, and the only authorship evidence there
        # is.
        if not _EPE_STAGED_NAME_RE.match(name):
            return
        path = os.path.join(directory, name)
        try:
            # NOT a link. os.remove would only drop the link itself, but a
            # name that matches the staged shape and is a link is not
            # something this module created, so leave it entirely alone.
            if _epe_is_reparse_point(path) or not os.path.isfile(path):
                return
            os.remove(path)
            _removed.append(path)
        except OSError as _e:
            # Deliberately logged. The retry loop in _epe_run_then_unlink
            # already warns when it cannot delete a file it owns; this path,
            # which is the one that can touch a file it does NOT own, used to
            # be the silent one. That asymmetry was backwards.
            logger.debug(f"epe sweep: could not remove {path}: {_e}")

    # Root of the input directory — pre-1.0.20 orphans only, one release long.
    try:
        for name in os.listdir(input_dir):
            _sweep_one(input_dir, name)
    except OSError as _e:
        logger.debug(f"epe sweep: could not list input dir: {_e}")

    # epe_tmp/ — EPE's own staging folder.
    tmp_dir = os.path.join(input_dir, _EPE_TMP_SUBDIR)
    # A symlink or a Windows junction here is followed by both os.path.isdir
    # and os.listdir, and os.remove on the joined child then deletes the REAL
    # file behind it. An `epe_tmp` link pointing at a photo folder emptied
    # that folder. Refuse rather than walk into it.
    if _epe_is_reparse_point(tmp_dir):
        logger.warning(
            f"epe sweep: {tmp_dir} is a link — not sweeping it. "
            f"Remove the link if this is not intentional.")
    elif os.path.isdir(tmp_dir):
        try:
            for name in os.listdir(tmp_dir):
                # Name-checked here too. "Everything in here is orphaned by
                # construction" is only true if EPE made the folder; a user
                # who happens to have one keeps their files.
                _sweep_one(tmp_dir, name)
        except OSError as _e:
            logger.debug(f"epe sweep: could not list {tmp_dir}: {_e}")

        # And then take the folder itself, if the sweep emptied it.
        #
        # The input directory is the user's own image library — on this install
        # it is the folder every render is saved into — so an empty `epe_tmp/`
        # sat there for ever, in a place they browse. It is created on demand by
        # each handler's os.makedirs, so removing it costs nothing but a mkdir
        # on the next staged video.
        #
        # os.rmdir IS the safety property, not a check before it: it refuses a
        # non-empty directory outright. So a folder holding anything at all —
        # a file that failed the name check, a file the user put there, a file
        # a live request is writing right now — survives untouched, and the
        # OSError is the ordinary case rather than an error worth a log line
        # above debug. Nothing here can reach a file, only an empty directory.
        try:
            os.rmdir(tmp_dir)
            logger.debug(f"epe sweep: removed empty {tmp_dir}")
        except OSError:
            pass

    if _removed:
        logger.info(f"EPE: swept {len(_removed)} orphaned staged file(s): "
                    + ", ".join(os.path.basename(p) for p in _removed[:8])
                    + ("…" if len(_removed) > 8 else ""))


def _epe_run_then_unlink(fn, path, claim=None):
    """Run fn(path), then delete `path` — in this thread, before returning.

    The delete has to happen in the same thread that used the file. Doing it in
    the request handler's `finally` races the worker: on a client disconnect
    the handler unwinds immediately while the worker still holds the file open,
    which fails outright on Windows and, on POSIX, unlinks a file the worker is
    still writing.

    `claim` is set first thing, so the handler can tell whether this ever ran.
    """
    if claim is not None:
        claim.set()
    try:
        return fn(path)
    finally:
        for _try in range(5):
            try:
                os.remove(path)
                break
            except FileNotFoundError:
                break
            except OSError:
                if _try < 4:
                    time.sleep(0.2)
        else:
            logger.warning(f"epe: could not remove staged file {path}")


# ── Cross-site request forgery ───────────────────────────────────────────────
# request.json() ignores Content-Type, so a plain `fetch(..., {method:"POST",
# headers:{"Content-Type":"text/plain"}, body:"{...}"})` from any page the user
# visits reaches these routes with no preflight and no consent. The attacker
# cannot READ the reply — same-origin policy still applies — but every one of
# these routes is worth triggering for its side effect alone.
_EPE_ALLOWED_ORIGINS = set(
    o.strip().rstrip("/").lower()
    for o in (os.environ.get("EPE_ALLOWED_ORIGINS") or "").split(",")
    if o.strip()
)


def _epe_same_origin(request) -> bool:
    """True if this request plausibly came from the ComfyUI page itself."""
    # Not every caller is an HTTP request: ComfyUI and the in-process test
    # harnesses invoke these handlers directly with a stand-in that has no
    # headers. There is no cross-site risk from a caller already inside the
    # process, and a guard that 500s its own callers is not a guard.
    headers = getattr(request, "headers", None)
    if headers is None:
        return True

    # Sec-Fetch-Site is set by the browser and cannot be forged by page script.
    # "cross-site" and "same-origin" are both decisive. "same-origin" has to be
    # trusted before the Origin/Host comparison below: a reverse proxy (vast.ai,
    # for one) rewrites Host, so that comparison refuses the page's own calls.
    # "same-site" is not enough — another port on this host is same-site.
    sfs = (headers.get("Sec-Fetch-Site") or "").lower()
    if sfs == "cross-site":
        return False
    if sfs == "same-origin":
        return True

    origin = headers.get("Origin")
    if not origin:
        # No Origin at all: a same-origin navigation, curl, or a non-browser
        # client. Browsers send Origin on every cross-origin request including
        # simple POSTs, so absence is not the attack shape.
        return True

    origin_l = origin.rstrip("/").lower()
    if origin_l in _EPE_ALLOWED_ORIGINS:
        return True
    try:
        o = urlparse(origin)
    except Exception:
        return False
    if o.scheme not in ("http", "https"):
        return False

    host = (headers.get("Host") or "").lower()
    if host and o.netloc.lower() == host:
        return True

    # No hostname-only fallback. request.url is built from the same Host
    # header compared above, so a "proxy rewrote Host" rescue was impossible
    # here — the only thing a hostname-only compare did was drop the PORT,
    # letting any other local web app (localhost:3000 et al.) reach these
    # routes: Sec-Fetch-Site is "same-site" between ports, not "cross-site".
    # A proxy whose browser sends no Sec-Fetch-Site belongs in EPE_ALLOWED_ORIGINS.
    return False


def _epe_guard(handler):
    """Refuse cross-site calls. Applied under @routes.post so the wrapper is
    what gets registered."""
    @functools.wraps(handler)
    async def _wrapped(request):
        # BEFORE the handler, because after it is too late: every handler
        # wraps its body in `except Exception` and returns a 500, so the
        # RuntimeError branch below — added to surface a shutdown as a 503 —
        # could never be reached. A request arriving during shutdown got an
        # opaque "Internal error — see the ComfyUI server log" instead.
        if getattr(_EPE_HOLDER, "_epe_closing", False):
            return web.json_response(
                {"error": "EPE is shutting down — retry after ComfyUI restarts"},
                status=503)
        if not _epe_same_origin(request):
            logger.warning(
                "EPE: refused a cross-site request to %s from origin %r",
                getattr(request, "path", "?"),
                getattr(getattr(request, "headers", None), "get", lambda _k: None)("Origin"))
            return web.json_response(
                {"error": "Cross-origin request refused"}, status=403)
        # Shutdown signal from any pool submit: surface as
        # 503 with the message. Otherwise the broad Exception catch in each
        # handler swallows it into an opaque 500 and the client sees
        # "Internal error — see the ComfyUI server log" during a graceful
        # shutdown, which is neither internal nor an error.
        try:
            return await handler(request)
        except RuntimeError as _re:
            _msg = str(_re) or "service unavailable"
            if "shutting down" in _msg.lower() or "cannot schedule new futures" in _msg.lower():
                return web.json_response({"error": _msg}, status=503)
            raise
    return _wrapped


# On the FIRST import: use the real routes table. On any subsequent import
# (registry + clone, ComfyUI-Manager reload) use a no-op stand-in — the
# routes are already registered from the first import and the router
# already dispatches to that copy's handlers. Redefining them here would
# just add twelve duplicate entries.
if _EPE_ALREADY_REGISTERED:
    class _EpeNoOpRoutes:
        def _noop(_self, _path):
            def _dec(_fn):
                return _fn
            return _dec
        post = _noop
        get  = _noop
    routes = _EpeNoOpRoutes()
else:
    routes = PromptServer.instance.routes


# ── Ollama integration for Vid2Prompt and Image2Prompt ────────────────────────

_OLLAMA_KNOWN_MODELS = [
    {"name": "qwen3.5:4b",  "diskGb": 3.4,  "label": "Qwen3.5 4B"},
    {"name": "qwen3.5:9b",  "diskGb": 6.6,  "label": "Qwen3.5 9B"},
    {"name": "qwen3.5:27b", "diskGb": 17.0, "label": "Qwen3.5 27B"},
]

# ═══════════════════════════════════════════════════════════════════════════════
# AESTHETIC POOL — rotates per call to give the LLM diverse, committed aesthetic
# references without collapsing onto a fixed menu every generation.
#
# MUST stay in sync with _EPE_AESTHETIC_POOL in epe_node.js. The client-side
# prompts (expand/variations/invert/img2img) and server-side prompts (image
# caption, video caption) each pick a random subset from this pool per call, so
# the pool's total size becomes the creative breadth of the node over time.
#
# Each entry is a concrete, named aesthetic tradition with enough specificity
# that a language model will recognize it.
# ═══════════════════════════════════════════════════════════════════════════════
_EPE_AESTHETIC_POOL = {
    "photographic": [
        "Kodak Portra 400 color negative, soft skin tones, forgiving highlight rolloff",
        "Kodak Portra 160 with cooler shadows and smooth grain",
        "Kodak Portra 800 for low-light portraiture with characteristic magenta shadows",
        "Kodak Ektar 100, highly saturated fine-grain color for landscape",
        "Kodak Gold 200, warm consumer-grade nostalgia",
        "Kodak UltraMax 400 with punchy saturated color",
        "Kodak ColorPlus 200 with muted vintage palette",
        "Kodachrome slide film, deep blues and reds, mid-century magazine look",
        "Kodak Vision3 500T cinema stock, warm-cool split color science",
        "Fujifilm Pro 400H, cooler greens and pastel skin tones",
        "Fuji Velvia 50, hyper-saturated landscape slide film",
        "Fuji Superia 400 with pronounced green shift",
        "Fuji Acros 100 black and white, smooth mid-tones",
        "CineStill 800T, halation-bloom around highlights, tungsten-balanced",
        "CineStill 50D daylight cinema stock with clean grain",
        "CineStill BwXX (Eastman Double-X), Schindler's List / Raging Bull look",
        "Kodak Tri-X 400, gritty documentary grain, deep blacks",
        "Kodak T-MAX 400, clean fine-grain portrait black and white",
        "Kodak T-MAX 3200 pushed, heavy grain for low-light reportage",
        "Ilford HP5 Plus 400, medium-contrast documentary monochrome",
        "Ilford Delta 3200 pushed for available-light night work",
        "Ilford FP4 Plus 125, crisp medium-speed mid-century b&w look",
        "Harman Phoenix stylized color film with shifted palette",
        "LomoChrome Metropolis, muted cinematic desaturated color",
        "LomoChrome Purple with shifted foliage to magenta",
        "LomoChrome Turquoise with cool tonal shift",
        "Agfa Vista 400 with warm natural tones",
        "Agfa Ultra 50, intensely saturated vintage color",
        "Cross-processed Ektachrome, E-6 in C-41, pushed contrast and shifted hue",
        "Bleach-bypass processing, silver retention, desaturated with crushed shadows",
        "Expired film aesthetic, color shifts, light leaks, unpredictable grain",
        "Autochrome early-1900s color, potato-starch mosaic texture, pastel muted hues",
        "Large-format 4x5 view camera, tilt-shift, slow shallow depth",
        "Hasselblad medium format 80mm f/2.8 square frame, rich tonality",
        "Mamiya 7 medium format rangefinder, sharp and quiet",
        "Pentax 67 medium format with creamy bokeh",
        "Leica M rangefinder 35mm, street documentary distance",
        "Leica summilux 50mm wide open, natural bokeh and micro-contrast",
        "Polaroid SX-70 instant with characteristic border and faded color",
        "Holga 120N plastic lens, vignetting, center sharpness, toy-camera softness",
        "Direct-flash fashion editorial with hard shadow and flat foreground",
        "Phone-camera snapshot with digital noise and auto-HDR flatness",
        "Anamorphic lens flare with horizontal blue streaks, 2.39:1 compression",
        "Tilt-shift miniaturization effect with selective plane of focus",
        "Wet-plate collodion with period-correct tonal range and imperfections",
        "Early daguerreotype plate, silvery high-key monochrome with frame edge",
    ],
    "painting": [
        "Mughal miniature manuscript technique in the Akbar atelier mode, fine brush on paper, intricate ornamental border, flat layered picture space, gold leaf accents and mineral pigments",
        "Mughal Hamzanama technique with dense narrative picture space, fine vermilion linework, tight overlapping compositional layers",
        "Rajput painting in the Kishangarh mode with flat mineral color, stylized elongated proportions, decorative border framing",
        "Pahari painting from the Kangra school with soft contour linework, pastel mineral washes, rolling green landscape backdrop",
        "Persian Safavid miniature, flat perspective, layered architecture, detailed textiles",
        "Ottoman miniature with calligraphic borders and jewel-bright pigments",
        "Tanjore painting with gold leaf and gemstone inlay, raised gesso relief",
        "Ajanta cave fresco style, earth pigments, curving female figures in tribhanga pose",
        "Bengal School watercolor technique in the Abanindranath Tagore manner, soft wet-on-wet wash, muted earth-tone palette, delicate outline",
        "Jamini Roy folk-art flat color with bold black outline",
        "Chinese gongbi meticulous court painting, fine line on silk, mineral pigment",
        "Chinese xieyi freehand ink wash, energetic brush, expressive landscape",
        "Song Dynasty landscape scroll, misty mountains, tiny travelers, blank-space composition",
        "Tang Dynasty court painting of elegant figures on silk",
        "Dunhuang Mogao cave mural, Buddhist iconography, earth-red and lapis",
        "Japanese Yamato-e style with gently sloping hills and decorative clouds",
        "Heian emaki handscroll composition, rooftop-removed interior view",
        "Sumi-e Zen ink wash, minimal brushstrokes, unmarked rice paper",
        "Japanese nihonga with mineral pigments and gold leaf ground",
        "Tibetan thangka technique with rigid symmetrical composition, flat mineral pigment in vermilion and turquoise, halo of gold flame pattern, fine-line detail",
        "Korean minhwa folk painting with flat stylized tigers or scholar's stationery",
        "Ethiopian Orthodox icon painting technique with flat frontal picture space, large-eyed stylized proportion, red-and-gold palette, fine linework on primed panel",
        "Ndebele painting technique with bold black-outlined geometric blocks, flat saturated color, architectural surface application",
        "Aboriginal Australian dot-painting technique with dense dotted pigment application, radial and linear patterning, earth-pigment palette",
        "Navajo sand-painting technique with symmetrical radial composition, earth-pigment color laid on flat ground, bold geometric shape",
        "Haida formline drawing technique with ovoid and U-shape building blocks, bold red-and-black two-color palette, interlocking positive/negative shape",
        "Mexican muralist style in the tradition of Rivera, Orozco, Siqueiros, monumental figures and social narrative",
        "Huichol yarn-on-beeswax technique with tight parallel yarn lines, saturated psychedelic color, bold flat symmetric patterning",
        "Dutch Golden Age chiaroscuro, Rembrandt-tradition portraiture, deep shadow, warm key light",
        "Vermeer-style Dutch interior with cool north-window light and precise still-life objects",
        "Baroque tenebrism in the Caravaggio manner, theatrical spotlighting from offscreen",
        "Pre-Raphaelite oil with botanical precision and saturated jewel tones",
        "Tonalist oil sketch, narrow value range, earth pigments, atmospheric haze",
        "Hudson River School landscape with luminous sky and sublime scale",
        "Impressionist plein air in the tradition of Monet, broken color, dappled light",
        "Post-impressionist impasto with thick palette-knife strokes",
        "Sorolla Spanish luminism, beach light, loose confident brushwork",
        "Fauvist flat areas of non-naturalistic color, Matisse tradition",
        "Cubist faceted-plane analysis in Picasso/Braque mode, muted palette",
        "Surrealist dreamscape with uncanny scale shifts in the Dalí or Magritte mode",
        "Abstract Expressionist action painting, gestural drips, large scale",
        "Nabi decorative flatness, Bonnard/Vuillard patterning",
        "Hopper-style American realism, stark shadows, isolated figures in empty architecture",
        "Frida Kahlo painting technique with flat folk-tradition figuration, saturated primary palette, symbolic still-life elements arranged around the subject",
        "Wifredo Lam painting technique in the Afro-Cuban modernist mode, cubist-influenced faceted forms, muted jungle-green and ochre palette",
        "Byzantine icon with gold ground, stylized elongated figures, flat hierarchic space",
        "Russian iconography in the Andrei Rublev tradition, soft tempera, luminous flesh tones",
    ],
    "illustration": [
        "Ukiyo-e woodblock technique in the Hokusai manner with bold black keyblock outline, flat areas of mineral pigment, Prussian blue accent, decorative compositional rhythm",
        "Ukiyo-e print technique in the Utamaro manner with elongated stylized proportion, richly patterned flat color areas, delicate keyblock linework",
        "Ukiyo-e print technique in the Hiroshige manner with stylized atmospheric color blocks, graded sky wash, rhythmic linear pattern",
        "Shin-hanga 20th-century Japanese print with Western perspective and moody lighting",
        "Sōsaku-hanga creative print, sole-artist carving, expressive gouge marks",
        "Chinese Suzhou woodblock print, Ming-Qing era, hand-colored bright pigments",
        "Ten Bamboo Studio multi-color block-printed album of flowers and birds",
        "Mianzhu folk New Year woodblock with bold auspicious figures",
        "Dürer-style Renaissance woodcut technique with dense cross-hatch, fine keyblock linework, high tonal contrast from pure white to deep black",
        "Chiaroscuro woodcut in the Ugo da Carpi manner, tonal color-block registration",
        "Edmund Evans color wood-block book illustration, Walter Crane/Kate Greenaway lineage",
        "Art Nouveau poster in the Mucha tradition, ornamental linework and muted flat color",
        "Art Deco poster in the Cassandre manner, streamlined geometry, airbrushed gradient",
        "Risograph print with registration offset, limited spot colors, grainy fill",
        "Silkscreen/screenprint with flat inks and halftone dot fills",
        "Linocut with confident knife-mark texture and bold contrast",
        "Ligne claire comic inking in the Hergé/Tintin tradition, even line weight, flat color",
        "Moebius European bande dessinée with intricate line and surreal landscape",
        "Gekiga adult Japanese comic with heavy hatching and noir mood",
        "Shoujo manga with decorative screentones, large eyes, floral backgrounds",
        "Seinen noir manga with dense crosshatch and hard shadow",
        "1960s children's book gouache in the Richard Scarry or Mary Blair mode",
        "1970s pulp paperback cover painting, airbrushed detail, saturated drama",
        "Push Pin Studios illustration in the Milton Glaser mode, flat color, psychedelic lettering",
        "1960s psychedelic concert poster, swirling organic lettering, vibrating complementary colors",
        "Polish poster school, expressive painterly illustration with surreal metaphor",
        "Cuban ICAIC film poster, flat silkscreen color, folk-political imagery",
        "Soviet propaganda poster in the Rodchenko mode, diagonal photomontage, red and black",
        "Saul Bass film-title graphic, cut-paper silhouette with bold color",
        "Emory Douglas-style political newspaper rendering with stark high-contrast black-and-white linework, bold flat color accent, poster-scale simplified silhouette",
        "Indian Rangoli floor design with symmetric geometric pattern in pigmented powder",
        "Islamic geometric zellij tile pattern, interlocking stars and polygons",
        "Persian manuscript border illumination with arabesque vine and gold",
        "Ethiopian magic scroll with stylized figures and talismanic lettering",
        "Papel picado cut-paper rendering with crisp silhouette cutouts, flat saturated color, lace-like perforation pattern",
        "Posada-style engraving rendering with crisp black linework, flat color fills, dense newspaper-era mark-making",
        "Soviet Constructivist book cover by Rodchenko with diagonal type and photomontage",
        "Scratchboard illustration with fine white lines on black background",
        "Pen-and-ink stippled editorial illustration in the Wall Street Journal hedcut style",
        "Watercolor children's book in the Beatrix Potter manner, soft washes, delicate contour",
    ],
    "animation": [
        "Studio Ghibli hand-painted watercolor backgrounds with detailed nature and pastel palette",
        "Studio Ghibli-adjacent Takahata Princess Kaguya soft-watercolor storybook mode",
        "Cartoon Saloon-style 2D rendering with geometric interlacing pattern decoration, flat saturated color fills, bold simplified silhouette",
        "Cartoon Saloon Wolfwalkers-style rendering with loose charcoal-drawn linework, hand-inked flat color fills, rough-paper paper texture",
        "Laika stop-motion with 3D-printed facial replacement, painterly miniature sets",
        "Aardman Animations British clay stop-motion in the Wallace and Gromit tradition",
        "Henry Selick dark puppet stop-motion with gothic miniature architecture",
        "Jan Švankmajer Czech stop-motion with found-object collage and uncanny texture",
        "Quay Brothers stop-motion in dusty amber light with decayed materials",
        "Pixar photoreal CGI with rich subsurface scattering and emotional lighting",
        "DreamWorks 3D animation with exaggerated character shapes and cinematic lighting",
        "Spider-Verse-style 2D/3D hybrid rendering with halftone dot patterns, chromatic aberration offsets, comic-panel linework and onomatopoeia flourishes",
        "Arcane painterly 3D with visible brushstroke texture and hand-painted look over 3D geometry",
        "Late-80s/early-90s Disney-era hand-drawn 2D rendering with clean keyblock outline, painted cel-style flat color, soft painted backgrounds",
        "Eyvind Earle-style rendering with flat decorative tapestry-like color areas, sharp geometric foliage silhouettes, gothic-arch compositional rhythm",
        "Richard Linklater rotoscope animation over live-action reference",
        "Ralph Bakshi rotoscoped fantasy with painterly gouache backgrounds",
        "Toei anime in the Dragon Ball / Sailor Moon mode, flat cel shading, high-contrast action",
        "Studio Trigger anime with saturated colors, bold linework, exaggerated action",
        "MAPPA / Ufotable compositing with painted-in rim light and particle VFX",
        "Satoshi Kon anime with grounded adult realism and unsettling editing",
        "Makoto Shinkai anime with hyper-detailed lit backgrounds and god-ray atmosphere",
        "Masaaki Yuasa fluid hand-drawn anime with loose proportion and surreal transformation",
        "UPA mid-century flat limited animation in the 1950s Gerald McBoing-Boing style",
        "Fleischer rubber-hose 1930s black-and-white cartoon with bouncy physicality",
        "Marvel/DC comic panel coloring with Ben-Day dots and bold ink outline",
        "Frank Miller-style comic rendering with high-contrast pure-black silhouettes, sparse spot-red accents, heavy negative space",
        "Watercolor indie comic in the David Mack Kabuki manner, loose painterly pages",
        "Mignola-style comic rendering with heavy black shadow shapes defining form, flat color held within the shapes, angular geometric poses",
        "French/Belgian bande dessinée album page, structured panel grid, precise color",
        "Cartoon Network Adventure Time loose wobbly-outline 2D with pastel backgrounds",
        "Rick and Morty style wobbly outline with oversized features and deadpan color",
        "Love Death and Robots anthology-range, photoreal to stylized 2D",
        "French Ernest et Célestine watercolor-outline storybook 2D",
        "Flow / Latvian 3D animation with minimalist painterly surfaces",
    ],
    "cinematography": [
        "Roger Deakins natural-source lighting with controlled shadow and innovative color, Blade Runner 2049 sulfur-haze and silver-winter register",
        "Roger Deakins sepia monochromatic grade in the Shawshank / Assassination of Jesse James mode",
        "Emmanuel Lubezki floating long takes with wide-angle lens and natural light, Tree of Life / Revenant mode",
        "Christopher Doyle smushy subjectivism and neon sadness, Wong Kar-wai handheld layered clutter",
        "Christopher Doyle step-printing blur and saturated mirror-surface reflection in the Chungking Express mode",
        "Vittorio Storaro Technicolor-inspired color theory with expressive key-hue staging, Apocalypse Now / Last Emperor",
        "Gordon Willis low-key chiaroscuro, overhead practical key light, Godfather Prince of Darkness mode",
        "John Alcott candlelit Barry Lyndon with period lens and no-electric sources, diffusion filters",
        "John Alcott / Kubrick one-point symmetry with wide-angle framing, Shining and 2001 mode",
        "Hoyte van Hoytema practical effects with large-format IMAX detail, Interstellar / Dunkirk",
        "Darius Khondji deep-dish paintbox saturation in the Se7en / City of Lost Children mode",
        "Robert Richardson halo backlighting bouncing off subject's face",
        "Bradford Young warm naturalism and soft underexposure in Selma / Arrival",
        "Greig Fraser desaturated cool-neutral with heavy atmosphere, Dune / Batman mode",
        "Chung Chung-hoon punchy saturated color with elegant camera movement, Park Chan-wook collaboration",
        "Sayombhu Mukdeeprom natural tropical light with Weerasethakul / Guadagnino grounded texture",
        "Janusz Kamiński warm period grading with harsh backlit windows, Spielberg collaboration",
        "Rodrigo Prieto handheld documentary urgency with practical-light realism",
        "Bill Pope wire-fu bluish steel Matrix world with green digital cast",
        "Conrad Hall backlit hair and golden-hour warm low-angle, American Beauty mode",
        "Néstor Almendros natural magic-hour light in the Days of Heaven mode",
        "Michael Ballhaus Scorsese tracking shots with warm saloon-tungsten practical light",
        "Vilmos Zsigmond flashed-negative muted pastel, McCabe & Mrs. Miller mode",
        "Storaro/Bertolucci theatrical color-coded interior, Conformist mode",
        "Eric Gautier French handheld naturalism with pastel grading",
        "Jordan Cronenweth Blade Runner 1982 smoke-and-neon chiaroscuro",
        "Anamorphic 2.39:1 with characteristic oval bokeh and horizontal lens flare",
        "Academy 1.37:1 locked-off classical framing",
        "Handheld vérité with motion-blur and rolling-shutter skew",
        "Steadicam floating follow through architectural space",
        "Dogme 95 handheld available-light grit with no artificial sources",
        "Neo-noir wet-street sodium-vapor reflection with rain haze",
        "Giallo saturated magenta-and-teal Dario Argento horror lighting",
        "Technicolor three-strip vivid primary color, Wizard of Oz / Singin' in the Rain mode",
    ],
    "graphic_design": [
        "Bauhaus geometric primary-color poster, sans-serif Futura/Kabel, asymmetric composition",
        "Russian Constructivist poster in the Rodchenko/Lissitzky mode, red-and-black diagonal photomontage",
        "Suprematist flat geometric composition in the Malevich mode, pure shape and primary color",
        "De Stijl red-yellow-blue grid with heavy black rules in the Mondrian manner",
        "Swiss International Typographic Style with Akzidenz-Grotesk/Helvetica on a tight grid, flush-left ragged right",
        "Memphis Group 1981 Sottsass playful eclectic with zigzags, squiggles, and terrazzo speckle",
        "Wolfgang Weingart Swiss Punk / New Wave typography with layered type and disrupted grid",
        "Push Pin Studios illustration-led design in the Milton Glaser / Seymour Chwast manner",
        "Art Nouveau Mucha poster with arched frame and ornamental flowing hair",
        "Art Deco Cassandre streamlined transportation poster, airbrush gradients, geometric type",
        "Italian Futurist typography with explosive word-lines in the Marinetti mode",
        "Dada photomontage with cut-paper fragmentation and ransom-note type",
        "Wiener Werkstätte geometric patterns with black-and-white grid motifs",
        "Brutalist graphic design with raw exposed elements, crude oversized type, asymmetric layout",
        "Cuban ICAIC film poster in the Niko / Reboiro / Azcuy tradition, silkscreen flat color, political metaphor",
        "Polish poster school, painterly surreal metaphor, hand-painted title type",
        "Grapus French collective poster with collaged political graphic energy",
        "Japanese graphic design in the Ikko Tanaka / Yusaku Kamekura mode, flat bold graphic with geometric face",
        "Chinese graphic design blending Western modernism with calligraphic ink",
        "Vignelli modernist American corporate identity in the NYC Subway / Helvetica tradition",
        "Tibor Kalman editorial irony with juxtaposition, Colors magazine mode",
        "Saul Bass cut-paper title sequence with bold silhouette and limited palette",
        "Paula Scher bold typographic Public Theater poster with colossal wood-type blocks",
        "Barbara Kruger declarative red-box-and-Futura-Bold Extended overlay on black-and-white photo",
        "David Carson Ray Gun magazine chaotic grid with overlapping type and disruptive layout",
        "Vaughan Oliver 4AD album cover with experimental photography and impressionistic type",
        "Peter Saville Factory Records minimalism with austere typography and restrained color",
    ],
    "digital_3d": [
        "Octane photoreal CGI with global illumination, chrome reflections, and physical-material accuracy",
        "Arnold ray-traced render with subsurface skin scattering and studio HDRI lighting",
        "Unreal Engine 5 real-time render with Lumen GI, Nanite detail, slight cinematic bloom",
        "V-Ray architectural render with cool neutral GI and sharp glass reflections",
        "Blender Cycles photoreal product render with studio softbox lighting",
        "Matte concept painting in the Syd Mead / Feng Zhu tradition, soft edges, atmospheric perspective",
        "Low-poly flat-shaded 3D with faceted geometry and pastel gradient sky",
        "Cel-shaded 3D with hand-inked outline and flat anime-style fill",
        "Arcane-style painterly 3D with hand-painted texture over 3D geometry, visible brushstrokes",
        "Gorillaz-style 2D-on-3D compositing with flat graphic character on photoreal background",
        "Voxel art with cubic block construction in the MagicaVoxel aesthetic",
        "Pixel art in a specific era — 8-bit NES palette, 16-bit Super Famicom, or 32-bit CPS-2 arcade",
        "Generative algorithmic art with code-driven geometric iteration",
        "Point-cloud LIDAR scan with dotted surface reconstruction",
        "Wireframe schematic with transparent surfaces and vector-grid background",
        "Clay render with uniform neutral matte material showing pure form and light",
        "Photogrammetry scan with real-world texture and slight mesh artifacts",
        "ASCII art character-grid rendering of the scene",
        "Retro CRT vaporwave aesthetic with scanlines, chromatic aberration, and glitch offset",
        "Houdini FX rigid-body destruction with volumetric dust and debris",
        "RenderMan Pixar-style physical render with soft shadows and bounce light",
        "Cinema 4D product visualization with gradient-infinity backdrop and rim light",
        "Glitched digital corruption with datamoshed color blocks and scan errors",
        "Early CGI 1990s aesthetic with gouraud-shaded low-detail models and reflective chrome",
        "Isometric 3D illustration with flat color, long shadow, and Monument Valley depth",
        "Risograph-over-3D with grainy two-tone finish applied to rendered geometry",
    ],
    "lighting": [
        "Rembrandt key lighting with triangular light on the far cheek and deep shadow on the near side",
        "Clamshell beauty lighting, twin sources from above and below, minimal shadow, even skin",
        "Split lighting with one side in full light and the other in full shadow",
        "Rim-lit silhouette with bright edge outline against a dark surround",
        "Chiaroscuro Caravaggio key light from upper-left with rapidly falling shadow",
        "Golden hour warm low-angle with long shadows and hazy backlight",
        "Blue hour cool ambient twilight, practical lights beginning to glow",
        "Overcast diffused sky as giant softbox, shadowless, slightly cool",
        "Sodium-vapor streetlight, amber-orange cast, high-color-temperature sky fill",
        "Mercury-vapor industrial light, greenish cool color",
        "Tungsten practical lamp in the frame as motivated warm key",
        "Fluorescent office light with green cast and hard overhead shadow",
        "Neon signage as key light with saturated magenta or cyan on face",
        "Candlelight only in the Barry Lyndon Alcott mode, warm flicker from below frame",
        "Firelight with warm flickering rim and dancing shadow",
        "Moonlight cool directional key with deep star-dotted sky",
        "Volumetric god-rays cutting through dusty air or mist",
        "Underwater caustics with wavering light patterns on subject",
        "Stage spotlight with hard circular pool of light and falloff darkness",
        "Window light with lace-curtain dappled pattern",
        "Bioluminescent underlight from below in cool cyan or green",
        "Thunderstorm strobing flash with momentary high-contrast reveal",
        "Snow-bounce fill, soft high-key with blue shadow tones",
        "Dappled forest light with sharp beams between leaves",
        "Sunrise rim-backlight with flare halos and lens ghosting",
        "High-noon hard overhead with deep self-shadow and bleached highlights",
        "Neon-wet-street reflection off rain-soaked asphalt",
        "Incandescent bare-bulb single-source hard shadow with warm spill",
    ],
    "color": [
        "Split-toning with teal shadows and amber highlights, Hollywood-blockbuster orange-and-teal grade",
        "Kodak Vision3 warm-cool cinema color science with natural skin tones",
        "Cross-processed E-6-in-C-41 with shifted shadow hues and boosted contrast",
        "Bleach-bypass desaturation with retained silver and crushed shadows",
        "Muted Wes Anderson-adjacent palette of dusty pink, mustard, and sage",
        "Oversaturated Kodachrome vintage slide palette with deep reds and blues",
        "Monochrome silver-gelatin print tonal range with full black to paper white",
        "Duotone print with two-color spot palette, e.g. black and Pantone red",
        "Risograph two-color overprint with visible registration offset and grainy fill",
        "Night scene in deep cyan and magenta neon contrast",
        "Earth-pigment palette with ochre, umber, raw sienna, and lead white",
        "Fauvist non-naturalistic saturated flat planes, green faces and orange trees",
        "Hopper palette of muted warm lamp-yellow against deep cool shadow",
        "Early technicolor three-strip vivid primaries with rich ruby reds",
        "Instagram filter-era muted teal-olive with faded blacks",
        "High-contrast grayscale with no mid-tones, Sin City aesthetic",
        "Pastel dream palette of soft pink, lavender, cream, and baby blue",
        "Autumnal warm palette with burnt orange, mustard yellow, deep maroon",
        "Arctic cool palette with white, ice blue, slate, and frost",
        "Desaturated wartime documentary palette with slight green shift",
        "Nan Goldin flash-saturated snapshot palette with red-eye and warm indoor mix",
        "Indian textile-inspired palette of saffron, indigo, vermilion, gold",
        "Japanese shibui restrained palette with muted earth tones and subtle accent",
        "Pantone-perfect graphic-design flat spot colors with no gradient",
    ],
}

# Placeholder tokens that prompts can use to inject rotated examples.
# At build-time, each placeholder is replaced with a random subset (default 4)
# from the corresponding pool category, joined like "A; B; C; D".
_EPE_AESTHETIC_PLACEHOLDERS = {
    "{{PHOTO_EXAMPLES}}":        "photographic",
    "{{PAINTING_EXAMPLES}}":     "painting",
    "{{ILLUSTRATION_EXAMPLES}}": "illustration",
    "{{ANIMATION_EXAMPLES}}":    "animation",
    "{{CINEMA_EXAMPLES}}":       "cinematography",
    "{{GRAPHIC_EXAMPLES}}":      "graphic_design",
    "{{DIGITAL_EXAMPLES}}":      "digital_3d",
    "{{LIGHTING_EXAMPLES}}":     "lighting",
    "{{COLOR_EXAMPLES}}":        "color",
}


# ── Style pool rules (mirrors _EPE_STYLE_POOL_RULES in epe_node.js) ───────────
# exclude: tradition categories whose menu lines are removed for this style.
# lighting / color: dedicated pools replacing the global ones.
_EPE_STYLE_POOL_RULES = {
    "midjourney": {
        "exclude": ["photographic", "graphic_design", "animation"],
        "lighting": [
            "volumetric god rays breaking through mist",
            "dramatic chiaroscuro with deep luminous shadow",
            "golden-hour rim light with atmospheric haze",
            "bioluminescent glow against dusk",
            "shafts of dusty light in a dark interior",
        ],
        "color": [
            "deeply saturated jewel tones with rich shadow color",
            "teal-and-gold complementary grade",
            "iridescent highlights over moody desaturated midtones",
            "ember-warm palette against cool atmospheric depth",
            "luminous pastels dissolving into darkness",
        ],
        "tone": "Favor painterly, atmospheric, dramatically lit vocabulary — more beautiful than reality.",
    },
    "dalle": {
        "exclude": ["photographic", "cinematography"],
        "lighting": [
            "soft directional key with gentle wraparound fill",
            "even friendly daylight, shadows soft and open",
            "warm lamplight with clean ambient bounce",
            "bright overcast with no hard edges",
            "cheerful morning sun through a window",
        ],
        "color": [
            "vibrant but harmonious palette, no clashing hues",
            "warm inviting tones with clean white breathing room",
            "candy-bright accents over soft neutrals",
            "storybook palette of friendly saturated primaries",
            "gentle pastel wash with one bold accent color",
        ],
        "tone": "Favor clean, friendly, illustration-leaning vocabulary with uncluttered staging.",
    },
    "gemini": {
        "exclude": ["painting", "illustration", "animation", "graphic_design", "digital_3d"],
        "lighting": [
            "natural available daylight, unmodified",
            "soft overcast with true-to-life shadow falloff",
            "window light with realistic ambient bounce",
            "open shade, even and neutral",
            "late-afternoon sun at a believable angle",
        ],
        "color": [
            "neutral true-to-life color, no visible grade",
            "accurate white balance with natural saturation",
            "documentary-neutral palette, faithful skin tones",
            "as-shot color with mild contrast",
            "clean daylight color rendition",
        ],
        "tone": "Favor clean photographic realism with natural light and neutral color.",
    },
    "meta": {
        "exclude": ["painting", "illustration", "animation", "graphic_design"],
        "lighting": [
            "golden-hour glow with soft directional warmth",
            "magic-hour backlight with gentle halation",
            "warm window light with dreamy falloff",
            "soft key with amber practicals in the background",
            "hazy late sun with gentle lens bloom",
        ],
        "color": [
            "warm moderate saturation with soft contrast",
            "honeyed golden palette with natural skin tones",
            "gentle warm grade, slightly lifted blacks",
            "sun-washed tones with creamy highlights",
            "amber-and-teal but restrained, grounded",
        ],
        "tone": "Favor cinematic-but-grounded vocabulary with warm golden light and natural texture.",
    },
    "photorealistic": {
        "exclude": ["painting", "illustration", "animation", "graphic_design", "digital_3d", "cinematography"],
        "lighting": [
            "Rembrandt key with soft fill, catchlight in the eyes",
            "single large softbox at 45 degrees, gentle falloff",
            "hard direct sunlight with crisp true shadows",
            "north-window light, painterly but real",
            "three-point studio setup with subtle rim separation",
        ],
        "color": [
            "faithful film-stock color, Portra-like skin rendition",
            "neutral grade with true blacks and unclipped highlights",
            "natural daylight balance, realistic saturation",
            "subtle warm bias, accurate fabric and skin tones",
            "clean colorimetric accuracy, no stylized grade",
        ],
        "tone": "Favor real-equipment photographic vocabulary: lens, aperture, film stock, lighting setup, true texture.",
    },
    "cinematic": {
        "exclude": ["painting", "illustration", "animation", "graphic_design", "digital_3d"],
        "lighting": [
            "motivated practicals with low-key falloff",
            "sodium-vapor streetlight against blue dusk",
            "hard slash of light through venetian blinds",
            "soft toplight with negative fill, moody contrast",
            "backlit smoke with anamorphic flare",
        ],
        "color": [
            "teal-orange complementary grade",
            "blue-graded night with warm practical accents",
            "bleach-bypass desaturation with hard contrast",
            "desaturated naturals, filmic contrast curve",
            "monochrome-leaning grade with one saturated accent",
        ],
        "tone": "Favor film grammar: anamorphic character, graded palettes, motivated light, intentional framing.",
    },
    "anime": {
        "exclude": ["photographic", "painting", "graphic_design", "digital_3d", "cinematography"],
        "lighting": [
            "cel-style two-tone shadow shapes with hard terminator",
            "gradient dusk sky glow behind the subject",
            "lens bloom off highlights, anime-style flare",
            "god rays through clouds in flat graded bands",
            "rim light drawn as a clean bright edge line",
        ],
        "color": [
            "flat cel color with saturated fills and clean edges",
            "Shinkai-style luminous sky gradients",
            "Ghibli-warm naturals with painterly background softness",
            "high-key pastel palette with pop accents",
            "dramatic seinen palette, desaturated with blood-red accent",
        ],
        "tone": "Favor anime vocabulary: cel shading, clean line work, expressive design, studio references where apt.",
    },
    "conceptArt": {
        "exclude": ["photographic", "graphic_design", "animation"],
        "lighting": [
            "mood-first atmospheric light, forms dissolving in haze",
            "single strong value read: dark silhouette against glowing sky",
            "bounce light blocked in loose planes",
            "rim-lit silhouette with unfinished edges",
            "overcast value study, local color suppressed",
        ],
        "color": [
            "limited three-color palette, value-first",
            "muted earth gamut with one saturated focal note",
            "gouache-like opaque color with visible strokes",
            "desaturated blues and grays with warm story accent",
            "monochromatic underpainting peeking through",
        ],
        "tone": "Favor concept-art vocabulary: loose brushwork, strong silhouette, mood-board energy, unfinished edges.",
    },
}

def _epe_style_rules(style):
    """The pool rules for a style id, or None.

    `_EPE_STYLE_POOL_RULES.get(style)` raises TypeError: unhashable type on a
    list or a dict, and `style` arrives in the request body — the browser sends
    whatever `epe_style.style` held in node.properties, which rides inside
    workflow files that are shared, hand-edited and written by other builds.
    One such file turned every caption on that node into HTTP 500.

    "default" and the empty string mean "no style", the same as before.
    """
    if not isinstance(style, str) or style == "default":
        return None
    return _EPE_STYLE_POOL_RULES.get(style)


def _epe_apply_aesthetic_rotation(text: str, per_category: int = 4,
                                  style: str = None, keep: set = None) -> str:
    """
    Substitute every ``{{CATEGORY_EXAMPLES}}`` token in ``text`` with a freshly-
    picked random subset from the corresponding pool category. Safe to call on
    strings with no placeholders — returns unchanged.

    style: optional style id from _EPE_STYLE_POOL_RULES — excluded tradition
    categories have their menu lines removed; dedicated lighting/color pools
    replace the global ones.
    keep: categories never excluded regardless of style (e.g. cinematography
    for the video builder, where it is the only tradition menu).
    """
    import random
    if not isinstance(text, str) or not text:
        return text
    n = max(1, min(10, per_category or 4))
    rules = _epe_style_rules(style)
    keep = keep or set()
    out = text
    for token, category in _EPE_AESTHETIC_PLACEHOLDERS.items():
        if token not in out:
            continue
        if rules and category in rules.get("exclude", []) and category not in keep:
            out = "\n".join(l for l in out.split("\n") if token not in l)
            continue
        pool = _EPE_AESTHETIC_POOL.get(category, [])
        if rules and category == "lighting" and rules.get("lighting"):
            pool = rules["lighting"]
        if rules and category == "color" and rules.get("color"):
            pool = rules["color"]
        if pool:
            picks = random.sample(pool, min(n, len(pool)))
            replacement = "; ".join(picks)
        else:
            replacement = "(aesthetic examples unavailable)"
        out = out.replace(token, replacement)
    return out


def _epe_style_slider_addendum(style: str = None, length_slider=None, focus_slider=None,
                               style_override=False) -> str:
    """Build the style tone line + safe slider modifiers appended to vision prompts."""
    parts = []
    rules = _epe_style_rules(style)
    if rules and rules.get("tone"):
        parts.append("STYLE VOCABULARY: " + rules["tone"])
    if style_override and rules:
        parts.append(
            "AESTHETIC OVERRIDE — write the output prompt AS IF the scene were "
            "rendered in the style target above, replacing the source's actual "
            "rendering style, medium, lighting, and global color grade with the "
            "style target's. Keep faithful: subjects, counts, poses, actions, "
            "scene layout, and named objects with their identity colors — a red "
            "bicycle stays red, expressed in the target style's idiom.")
    try:
        ln = int(length_slider) if length_slider is not None else 50
    # OverflowError too: `1e999` is plain valid JSON, decodes to inf, and
    # int(inf) raises it — straight out to the handler's 500 tail. The same
    # class round 41 fixed for page numbers, missed here.
    except (TypeError, ValueError, OverflowError):
        ln = 50
    if ln <= 25:
        parts.append("WORD COUNT OVERRIDE — this replaces any word-count target above: keep the output terse, roughly 50-100 words.")
    elif ln <= 49:
        parts.append("WORD COUNT OVERRIDE — this replaces any word-count target above: around 100-160 words.")
    elif ln >= 76:
        parts.append("WORD COUNT OVERRIDE — this replaces any word-count target above: richly detailed, 260-300 words.")
    elif ln >= 51:
        parts.append("WORD COUNT OVERRIDE — this replaces any word-count target above: expansive, around 200-260 words.")
    try:
        fc = int(focus_slider) if focus_slider is not None else 50
    except (TypeError, ValueError, OverflowError):
        fc = 50
    if fc <= 30:
        parts.append("Cover the full scene, including background and atmosphere, not just the main subject.")
    elif fc >= 70:
        parts.append("Stay tightly focused on the main subject; keep background description brief.")
    return "\n".join(parts)


# ── Video caption template ────────────────────────────────────────────────────
# Contains {{CINEMA_EXAMPLES}}, {{LIGHTING_EXAMPLES}}, {{COLOR_EXAMPLES}} which
# are substituted with a fresh random subset by _build_video_system_prompt().
_OLLAMA_VID_SYSTEM_PROMPT_TEMPLATE = (
    "You write video generation prompts for modern video diffusion models "
    "(Wan 2.2, Hunyuan Video, CogVideoX, LTX, and similar). You are shown "
    "evenly-spaced frames from a short clip. Describe only what is actually "
    "visible. Do not invent elements you cannot see. Infer motion from how "
    "subjects shift between frames; if something is still, say so.\n\n"
    "VISIBLE-SUBJECT FIDELITY — hard rule. Describe the actual subject(s) "
    "visible. Do not substitute similar-looking things, do not upgrade to "
    "sound evocative, and do not let a cinematographic tradition you "
    "recognize pull the subject toward that tradition's typical content. If "
    "frames show an elephant, say elephant. If frames show three people, say "
    "three. The tradition is the HOW, not the WHAT.\n\n"
    "IMMERSIVE VISUAL DETAIL — describe every visible noun with concrete "
    "detail. Observed \"woman\" → age range visible, eye color, hair, "
    "expression, posture, clothing. DO NOT invent ethnicity, religion, or "
    "identity-defining traits not visibly clear. Observed \"lawn\" → "
    "edging, color, mow pattern, condition. Surfaces get active behavior: "
    "what does the material do under the observed light. The tradition you "
    "name isn't just a label — its vocabulary describes the scene.\n\n"
    "Identify the specific cinematographic tradition visible. Rotating "
    "anchors (match against, or name a similar one):\n"
    "  {{CINEMA_EXAMPLES}}\n\n"
    "Name the likely camera/lens behavior (shallow focus, wide-angle, macro, "
    "long-lens compression, anamorphic flare).\n\n"
    "ENCODER RULES — written for diffusion text encoders:\n"
    "- The FIRST sentence names the subject and the rendering tradition.\n"
    "- Direct declarative description only. Never \"The scene captures\" or "
    "\"creating a sense of.\"\n"
    "- State what IS there. Never describe by absence — \"no harsh shadows\" "
    "becomes \"soft diffuse shadows.\"\n"
    "- Place elements spatially: \"to her left,\" \"lower foreground.\"\n"
    "- Text visible in the frames stays in \"double quotes\" verbatim.\n\n"
    "Write one flowing paragraph of 170-190 words covering, in order:\n"
    "1. Cinematographic tradition and camera behavior — named style, "
    "framing, movement inferred from frame shifts.\n"
    "2. Subjects — actual subjects with immersive detail, what each is, "
    "how constructed, clothing, expression.\n"
    "3. Composition — placement, foreground/midground/background, depth.\n"
    "4. Motion — each moving element's direction, speed, quality. Trajectory "
    "across the clip. For still elements, say so.\n"
    "5. Environment — interior/exterior, ground, atmospheric effects, "
    "background.\n"
    "6. Lighting — direction, hardness, color, named behavior. Anchors "
    "(rotating): {{LIGHTING_EXAMPLES}}.\n"
    "7. Color treatment — dominant/secondary colors, specific grade. "
    "Anchors (rotating): {{COLOR_EXAMPLES}}.\n\n"
    "Replace empty quality words. \"Beautiful,\" \"detailed,\" \"intricate,\" "
    "\"stunning,\" \"masterpiece,\" \"4k/8k,\" \"award-winning\" → replace "
    "with a concrete quality or specific detail, or delete.\n\n"
    "Plain descriptive prose. No keyword lists, no parentheses weighting, "
    "no markdown. Describe only what you can see.\n\n"
    "Output ONLY the prompt paragraph. No preamble, no labels, no "
    "<think> tags."
)


# ── Image caption template ────────────────────────────────────────────────────
# Contains the full 7 aesthetic-category placeholders. Substituted at call-time
# by _build_image_system_prompt().
_OLLAMA_IMG_SYSTEM_PROMPT_TEMPLATE = (
    "You write image generation prompts for modern open-weight diffusion "
    "models (Flux 2, Qwen-Image, Z-Image, and similar). Describe only what "
    "is actually visible in the image. Do not invent or add elements not "
    "present. But describe with enough aesthetic specificity that the "
    "resulting prompt could recreate the look.\n\n"
    "VISIBLE-SUBJECT FIDELITY — hard rule. Describe the actual subject(s). "
    "Do not substitute similar-looking things, do not upgrade to sound "
    "evocative, and do not let an aesthetic tradition you recognize pull "
    "the subject toward that tradition's typical content. If the image "
    "shows an elephant, say elephant. If three people are visible, say "
    "three. The tradition is the HOW, not the WHAT.\n\n"
    "IMMERSIVE VISUAL DETAIL — describe every visible noun with concrete "
    "detail. Observed \"woman\" → age range visible, eye color, hair, "
    "expression, posture, fabric and cut of clothing, what her hands are "
    "doing. DO NOT invent ethnicity, religion, or identity-defining traits "
    "not visibly clear. Observed \"lawn\" → edging, color, mow pattern, "
    "condition. Observed \"window\" → pane type, what's on the sill, "
    "light quality. Surfaces get active behavior: what does the material "
    "do under the observed light.\n\n"
    "Identify the specific tradition visible. If it looks like film "
    "photography, name plausible film stock and lens behavior. If a "
    "painting, name the likely medium and tradition. Rotating anchors:\n"
    "  • photographic: {{PHOTO_EXAMPLES}}\n"
    "  • painting: {{PAINTING_EXAMPLES}}\n"
    "  • illustration/print: {{ILLUSTRATION_EXAMPLES}}\n"
    "  • graphic-design/poster: {{GRAPHIC_EXAMPLES}}\n"
    "  • cinematography: {{CINEMA_EXAMPLES}}\n"
    "  • animation/comic: {{ANIMATION_EXAMPLES}}\n"
    "  • digital/3D: {{DIGITAL_EXAMPLES}}\n\n"
    "ENCODER RULES — written for diffusion text encoders:\n"
    "- The FIRST sentence names the subject and the rendering tradition.\n"
    "- Direct declarative description only. Never \"The scene captures\" or "
    "\"creating a sense of.\"\n"
    "- State what IS there. Never describe by absence — \"no harsh shadows\" "
    "becomes \"soft diffuse shadows.\"\n"
    "- Place elements spatially: \"to her left,\" \"lower foreground.\"\n"
    "- Text visible in the image stays in \"double quotes\" verbatim.\n\n"
    "Cover in one flowing paragraph of 170-190 words: rendering tradition "
    "and medium; the actual subject(s) with immersive detail; composition; "
    "environment; lighting — anchors: {{LIGHTING_EXAMPLES}}; color treatment "
    "— anchors: {{COLOR_EXAMPLES}}; surface texture behavior.\n\n"
    "Replace empty quality words. \"Beautiful,\" \"detailed,\" \"intricate,\" "
    "\"stunning,\" \"masterpiece,\" \"4k/8k,\" \"award-winning\" → replace "
    "with a concrete quality or specific detail, or delete.\n\n"
    "Plain descriptive prose. No keyword lists, no parentheses weighting, "
    "no markdown. Describe only what is in the image.\n\n"
    "Output ONLY the prompt paragraph. No preamble, no labels, no "
    "<think> tags."
)


def _build_video_system_prompt(style: str = None, length_slider=None, focus_slider=None,
                               style_override=False) -> str:
    """Assemble the video caption system prompt with a fresh random subset of
    aesthetic examples for this call. Call once per request, not at import.
    Cinematography is protected from style exclusion — it is the only
    tradition menu in the video template."""
    out = _epe_apply_aesthetic_rotation(
        _OLLAMA_VID_SYSTEM_PROMPT_TEMPLATE, style=style, keep={"cinematography"})
    extra = _epe_style_slider_addendum(style, length_slider, focus_slider, style_override)
    return out + ("\n\n" + extra if extra else "")


def _build_image_system_prompt(style: str = None, length_slider=None, focus_slider=None,
                               style_override=False) -> str:
    """Assemble the image caption system prompt with a fresh random subset of
    aesthetic examples for this call. Call once per request, not at import."""
    out = _epe_apply_aesthetic_rotation(_OLLAMA_IMG_SYSTEM_PROMPT_TEMPLATE, style=style)
    extra = _epe_style_slider_addendum(style, length_slider, focus_slider, style_override)
    return out + ("\n\n" + extra if extra else "")


def _epe_url_is_loopback(url: str) -> bool:
    """True only if the URL host is localhost / a loopback IP — i.e. Ollama
    would be on THIS machine, so it is safe for us to try to start it."""
    try:
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").strip()
        if host in ("localhost",):
            return True
        return ipaddress.ip_address(host).is_loopback
    except Exception:
        return False


# Handles of the servers we launched. `start_new_session=True` changes the
# SESSION, not the parent — `ollama serve` stays a child of the ComfyUI
# process — so a launch that exits immediately (the usual case: the port is
# already bound) leaves an unreaped entry in the process table for as long as
# ComfyUI runs. One per click of "check Ollama".
_EPE_SPAWNED = []
# One launch at a time, and not again for a while. There was no lock, no
# in-flight de-duplication and no cooldown, so N concurrent /epe/ollama/check
# requests all reached Popen and forked the ComfyUI process — which holds the
# CUDA context and the model weights — N times, with all but one failing to
# bind the port and exiting. The lock also protects _EPE_SPAWNED itself, which
# _epe_reap_spawned REBOUND rather than mutated: two pool threads racing there
# dropped each other's handles before anything had poll()ed them.
_EPE_SPAWN_LOCK     = threading.Lock()
_EPE_SPAWN_COOLDOWN = 30.0    # seconds
_EPE_SPAWN_LAST     = 0.0     # monotonic — last SUCCESSFUL launch
_EPE_SPAWN_FAILED_AT = 0.0    # monotonic — last launch that could not fork

# In-flight auto-start dedupe. Two rapid /epe/ollama/check requests both
# found "not running", both spawned once (protected by _EPE_SPAWN_LOCK +
# cooldown above), but then each spun their own 15 s poll loop looking
# for the port to come up. The second is redundant — the first will do
# the polling. Key: normalized ollama_url → asyncio.Event set when the
# primary handler finishes waiting.
_EPE_AUTOSTART_INFLIGHT = _epe_singleton("_EPE_AUTOSTART_INFLIGHT", dict)


def _epe_reap_spawned():
    """poll() every server we launched, dropping the ones that have exited.

    poll() is what performs the wait, so calling it is the reaping. Kept small
    and never awaited: this runs in the same executor call as the launch."""
    live = []
    for p in list(_EPE_SPAWNED):
        try:
            if p.poll() is None:
                live.append(p)
        except Exception:
            pass
    # In place. Rebinding the name let a concurrent launcher append to the
    # list object this call is about to replace, so its handle vanished
    # unreaped. Callers hold _EPE_SPAWN_LOCK.
    _EPE_SPAWNED[:] = live


def _epe_try_start_ollama(ollama_url: str):
    """Attempt to start a local Ollama server. Returns a reason string:
    'spawned' on success launching the process, or a failure reason that the
    frontend turns into a targeted message. Never starts a remote Ollama."""
    global _EPE_SPAWN_LAST, _EPE_SPAWN_FAILED_AT
    if not _epe_url_is_loopback(ollama_url):
        return "remote"                 # not our machine — can't start it
    exe = shutil.which("ollama")
    if not exe:
        return "not_on_path"            # binary not found for this process
    # Serialised and rate-limited. There was no lock, no in-flight
    # de-duplication and no cooldown, so N concurrent /epe/ollama/check
    # requests all reached Popen and forked the ComfyUI process — which holds
    # the CUDA context and the model weights — N times, with all but one
    # failing to bind the port and exiting. A caller that finds one already
    # coming up is told "spawned", which is true, and waits for that one.
    with _EPE_SPAWN_LOCK:
        _epe_reap_spawned()
        if _EPE_SPAWNED:
            return "spawned"            # one we launched is still running
        _now = time.monotonic()
        if _now - _EPE_SPAWN_LAST < _EPE_SPAWN_COOLDOWN:
            return "spawned"            # one was launched moments ago
        # A FAILED launch is rate-limited too, on its own stamp. Reporting it
        # as "spawned" was the round-40 bug — the frontend showed "starting
        # Ollama…" and the poll loop waited fifteen seconds for a server that
        # was never started — but stamping nothing at all removed the rate
        # limit entirely on that path: a binary present on PATH but not
        # executable made every single /epe/ollama/check re-attempt the
        # fork/exec, once per poll, for as long as the panel was open.
        if _now - _EPE_SPAWN_FAILED_AT < _EPE_SPAWN_COOLDOWN:
            return "spawn_failed"       # one failed moments ago; same answer
        _r = _epe_popen_ollama(exe)
        if _r == "spawned":
            _EPE_SPAWN_LAST = _now
        else:
            _EPE_SPAWN_FAILED_AT = _now
        return _r


def _epe_popen_ollama(exe):
    """The launch itself. The caller holds _EPE_SPAWN_LOCK."""
    try:
        kwargs = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if os.name == "nt":
            # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP so it outlives us
            kwargs["creationflags"] = 0x00000008 | 0x00000200
        else:
            kwargs["start_new_session"] = True   # detach from ComfyUI on POSIX
        _proc = subprocess.Popen([exe, "serve"], **kwargs)
        # Held so a later call can poll() it. Bounded: the list only ever
        # holds servers that are still running, and there is at most one real
        # Ollama per machine.
        _EPE_SPAWNED.append(_proc)
        if len(_EPE_SPAWNED) > 32:
            del _EPE_SPAWNED[:-32]
        return "spawned"
    except Exception as e:
        logger.warning(f"EPE: could not launch 'ollama serve': {e}")
        return "spawn_failed"


async def _epe_probe_ollama(ollama_url: str):
    """Return (running: bool, installedModels: [str], visionModels: [str] or
    None when this Ollama does not say what its models can do). Generous timeout so a
    cold start / model-loading server isn't misread as 'not running'."""
    try:
        async with _epe_ollama_session() as session:
            async with session.get(
                f"{ollama_url}/api/tags",
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=12),
            ) as resp:
                if resp.status == 200:
                    data = await _epe_json_capped(resp)
                    if not isinstance(data, dict):
                        return False, [], None
                    # `{"models": "none"}` iterated CHARACTERS and
                    # `{"models": ["qwen"]}` iterated STRINGS; either way
                    # `m.get` raised AttributeError into the bare `except`
                    # below, so a server that IS running reported as down —
                    # and epe_ollama_check then forked `ollama serve` and
                    # spent its poll loop proving the same thing 24 times.
                    # ollamaUrl is client-supplied and any private address is
                    # accepted, so this shape is not hypothetical.
                    names, sees, told = [], [], False
                    for m in map(_epe_d, _epe_l(data.get("models"))):
                        name = _epe_s(m.get("name")) or _epe_s(m.get("model"))
                        if not name:
                            continue
                        names.append(name)
                        told = told or "capabilities" in m
                        if "vision" in _epe_l(m.get("capabilities")):
                            sees.append(name)
                    return True, names, (sees if told or not names else None)
    except Exception:
        pass
    return False, [], None


@routes.post("/epe/ollama/check")
@_epe_guard
async def epe_ollama_check(request):
    """
    Check if Ollama is running and which known models are installed. If it is
    not reachable and it lives on this machine, try to start it automatically
    (spawn `ollama serve`) and wait for it to come up.
    Returns: { running, ollamaUrl, installedModels, visionModels, knownModels, autoStart }
      autoStart: null | 'spawned' | 'not_on_path' | 'remote' | 'spawn_failed'
                 | 'already_starting'  (another check is mid-spawn for this URL)
    """
    try:
        body = await _epe_json_object(request)
        if body is None:
            return web.json_response(
                {"error": "request body must be a JSON object"}, status=400)
        ollama_url = _epe_normalize_ollama_url(body.get("ollamaUrl", "http://localhost:11434"))
        _u_err = await _epe_dns_check_msg(_epe_check_ollama_url, ollama_url)
        if _u_err:
            return web.json_response({"error": _u_err}, status=400)

        # Reap any zombie ollama we spawned earlier. `_epe_reap_spawned` was
        # previously called only when `running` was false (via
        # `_epe_try_start_ollama`), so a spawn that exited immediately
        # followed by the user starting ollama by hand left a <defunct>
        # child until process shutdown. Running it here catches both cases.
        #
        # NON-BLOCKING, because this runs on ComfyUI's event loop.
        # _epe_try_start_ollama holds this same lock in a pool thread across
        # subprocess.Popen(..., start_new_session=True) — and start_new_session
        # disables CPython's posix_spawn fast path, so that is a real fork() of
        # the ComfyUI process with its CUDA context and model weights resident.
        # A blocking acquire here stopped the whole loop — websockets, /prompt,
        # queue updates, every other node — for the duration: 1.66 s measured
        # with two EPE nodes checking at once.
        #
        # Skipping is free. The holder is _epe_try_start_ollama, which reaps
        # on its own way through, and the atexit hook reaps whatever is left.
        if _EPE_SPAWN_LOCK.acquire(blocking=False):
            try:
                _epe_reap_spawned()
            except Exception:
                pass
            finally:
                _EPE_SPAWN_LOCK.release()

        running, installed, vision = await _epe_probe_ollama(ollama_url)

        auto_start = None
        if not running:
            # Dedupe against a concurrent /epe/ollama/check that already
            # started the auto-start dance for the same URL. Without this,
            # a second click while the first is still in its 15 s poll loop
            # burns its own 15 s waiting on the same port.
            _inflight = _EPE_AUTOSTART_INFLIGHT.get(ollama_url)
            if _inflight is not None:
                try:
                    # 18 s = 15 s primary poll + a little probe headroom.
                    await asyncio.wait_for(_inflight.wait(), timeout=18.0)
                except asyncio.TimeoutError:
                    pass
                running, installed, vision = await _epe_probe_ollama(ollama_url)
                # The PRIMARY's outcome, if it left one. "already_starting"
                # means "someone is spawning it, wait" — which is a lie when
                # the primary's real answer was `not_on_path` (Ollama is not
                # installed) or `spawn_failed`. Two nodes open on a machine
                # without Ollama used to give one of them correct install
                # instructions and the other "wait a few seconds", for up to
                # 18 s — past the frontend's own 20 s abort.
                _primary = getattr(_inflight, "_epe_outcome", None)
                if _primary in ("not_on_path", "spawn_failed"):
                    auto_start = _primary
                else:
                    auto_start = "already_starting"
            else:
                _done = asyncio.Event()
                _EPE_AUTOSTART_INFLIGHT[ollama_url] = _done
                try:
                    # shutil.which walks PATH and Popen forks: both are blocking,
                    # and both were running on the event loop that ComfyUI uses to
                    # execute the graph.
                    auto_start = await asyncio.get_running_loop().run_in_executor(
                        _EPE_POOL, _epe_try_start_ollama, ollama_url)
                    # Published on the Event itself, which is the object every
                    # deduped waiter already holds. Set before the poll loop,
                    # so a waiter that wakes on the timeout rather than on
                    # `_done` still sees it.
                    try:
                        _done._epe_outcome = auto_start
                    except Exception:
                        pass
                    if auto_start == "spawned":
                        # A WALL CLOCK, not a fixed iteration count. Each probe has
                        # its own 12 s ceiling, so twenty-four of them against a port
                        # that accepts and then stalls held this handler — and a
                        # connection per iteration — for about five minutes.
                        _wait_until = asyncio.get_running_loop().time() + 15.0
                        while asyncio.get_running_loop().time() < _wait_until:
                            await asyncio.sleep(0.5)
                            running, installed, vision = await _epe_probe_ollama(ollama_url)
                            if running:
                                break
                finally:
                    # Wake any deduped waiter and drop the slot BEFORE any
                    # return path. A crashed primary must not permanently
                    # pin future auto-starts on this URL.
                    _EPE_AUTOSTART_INFLIGHT.pop(ollama_url, None)
                    _done.set()

        logger.info(f"EPE: ollama check running={running} autoStart={auto_start} "
                    f"models={len(installed)}")
        # Version in the response so a bug report always carries it,
        # without asking the reporter to paste startup logs. See __init__.py
        # for the discovery order (importlib.metadata → pyproject fallback).
        try:
            from . import EPE_VERSION as _epe_version
        except Exception:
            _epe_version = "unknown"
        return web.json_response({
            "running":         running,
            "ollamaUrl":       ollama_url,
            "installedModels": installed,
            "visionModels":    vision,
            "knownModels":     _OLLAMA_KNOWN_MODELS,
            "autoStart":       auto_start,
            "epeVersion":      _epe_version,
        })

    except Exception as e:
        logger.error(f"Error in epe_ollama_check: {e}", exc_info=True)
        return web.json_response({"error": "Internal error — see the ComfyUI server log"}, status=500)


@routes.post("/epe/ollama/generate")
@_epe_guard
async def epe_ollama_generate_proxy(request):
    """
    Server-side proxy for Ollama's /api/generate (text features). Browsers can
    only call Ollama directly from localhost origins — any other origin gets a
    CORS 403. Backend-to-Ollama requests carry no Origin, so routing through
    here works regardless of how ComfyUI is accessed, with no OLLAMA_ORIGINS.
    Body: the normal Ollama generate payload plus "ollamaUrl".
    Streams Ollama's NDJSON response back unchanged.
    """
    try:
        body = await _epe_json_object(request)
        if body is None:
            return web.json_response(
                {"error": "request body must be a JSON object"}, status=400)
        ollama_url = _epe_normalize_ollama_url(body.pop("ollamaUrl", "") or "http://localhost:11434")
        _u_err = await _epe_dns_check_msg(_epe_check_ollama_url, ollama_url)
        if _u_err:
            return web.json_response({"error": _u_err}, status=400)

        timeout = aiohttp.ClientTimeout(total=600, sock_read=300)
        async with _epe_ollama_session(timeout=timeout) as session:
            async with session.post(f"{ollama_url}/api/generate", json=body,
                                    allow_redirects=False) as upstream:
                if upstream.status != 200:
                    text = await _epe_text_capped(upstream)
                    logger.warning("epe_ollama_generate proxy: Ollama HTTP %s: %s",
                                   upstream.status, text[:400])
                    # 502, not Ollama's own status: a 500 from Ollama was
                    # arriving at the browser as a 500 attributed to ComfyUI.
                    # Ollama's own `error` string is worth keeping — "model 'x'
                    # not found" is the message the user needs — but the raw
                    # body is not, and it is bounded here either way.
                    _msg = "Ollama returned HTTP %d" % upstream.status
                    try:
                        _j = json.loads(text)
                        if isinstance(_j, dict) and isinstance(_j.get("error"), str):
                            _msg = _j["error"][:300]
                    except Exception:
                        pass
                    return web.json_response({"error": _msg}, status=502)
                resp = web.StreamResponse()
                resp.headers["Content-Type"] = upstream.headers.get(
                    "Content-Type", "application/x-ndjson")
                await resp.prepare(request)
                # Past prepare() the response is committed: the status line and
                # headers are on the wire and part of the body may be too.
                # Returning a web.json_response from here — which is what the
                # handler's outer `except Exception` did — hands aiohttp a
                # SECOND response for the same request, and the stream never
                # gets its terminating chunk. The browser's fetch promise then
                # never settles: the editor sits in "streaming" with the
                # textarea read-only until the page is reloaded.
                #
                # The old catch tuple missed the two failures that actually
                # happen. `aiohttp.ClientPayloadError` (Ollama dies mid-body,
                # e.g. OOM-killed or restarted) and `asyncio.TimeoutError`
                # (sock_read=300 on a stalled generate) are neither
                # ConnectionError nor CancelledError.
                try:
                    async for chunk in upstream.content.iter_any():
                        await resp.write(chunk)
                except (ConnectionResetError, ConnectionError, asyncio.CancelledError):
                    # Browser aborted (user cancel) — stop pulling from Ollama.
                    # The socket is already gone; there is nothing to finish.
                    return resp
                except Exception as _exc:
                    logger.warning(
                        "epe_ollama_generate proxy: upstream stream ended "
                        "early (%s: %s)", type(_exc).__name__, _exc)
                    # An NDJSON line in the shape the frontend already handles,
                    # so the editor leaves streaming state and shows the reason.
                    try:
                        await resp.write(json.dumps(
                            {"error": "Ollama stopped responding mid-reply"}
                        ).encode() + b"\n")
                    except Exception:
                        pass
                try:
                    await resp.write_eof()
                except (ConnectionResetError, ConnectionError):
                    pass
                return resp

    except aiohttp.ClientConnectorError:
        return web.json_response(
            {"error": "Could not reach Ollama — is it running?"}, status=502)
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        # A stalled Ollama (the 600 s / 300 s ceilings) raises TimeoutError,
        # and a socket that dies before the response raises ClientOSError or
        # ServerDisconnectedError — none of them ClientConnectorError, so all
        # three reached the generic handler as HTTP 500.
        return _epe_upstream_error("epe_ollama_generate proxy", e, "Ollama")
    except Exception as e:
        logger.error(f"Error in epe_ollama_generate proxy: {e}", exc_info=True)
        return web.json_response({"error": "Internal error — see the ComfyUI server log"}, status=500)


@routes.post("/epe/ollama/pull")
@_epe_guard
async def epe_ollama_pull(request):
    """
    Pull an Ollama model. Streams progress back as newline-delimited JSON.
    POST body: { "modelName": "qwen3-vl:8b", "ollamaUrl": "http://localhost:11434" }
    """
    try:
        body = await _epe_json_object(request)
        if body is None:
            return web.json_response(
                {"error": "request body must be a JSON object"}, status=400)
        model_name = _epe_s(body.get("modelName")).strip()
        # A registry-qualified reference (host/user/model) tells Ollama to fetch
        # from somewhere else entirely, so only a plain name:tag is accepted.
        if model_name and not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}(:[A-Za-z0-9._-]{1,63})?$", model_name):
            return web.json_response(
                {"error": "modelName must be a plain name or name:tag"}, status=400)
        ollama_url = _epe_normalize_ollama_url(body.get("ollamaUrl", "http://localhost:11434"))
        _u_err = await _epe_dns_check_msg(_epe_check_ollama_url, ollama_url)
        if _u_err:
            return web.json_response({"error": _u_err}, status=400)

        if not model_name:
            return web.json_response({"error": "Missing modelName"}, status=400)

        response = web.StreamResponse()
        response.headers["Content-Type"] = "application/x-ndjson"
        await response.prepare(request)

        try:
            async with _epe_ollama_session() as session:
                async with session.post(
                    f"{ollama_url}/api/pull",
                    json={"name": model_name, "stream": True},
                    # Fifteen minutes, not an hour: long enough for a large
                    # model on a slow link, short enough that a stuck pull
                    # does not hold a streaming response open all afternoon.
                    # No total ceiling at all. The plugin's own model list includes
                    # 17 GB pulls, which a 900s total killed mid-transfer on
                    # ordinary links. sock_read catches a STUCK pull instead —
                    # a healthy pull streams progress lines continuously.
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=None, sock_connect=30,
                                                  sock_read=300),
                ) as resp:
                    if resp.status != 200:
                        # This branch did not exist: the body was streamed to
                        # the browser as pull progress whatever the status was,
                        # so an error page arrived as NDJSON garbage. With
                        # allow_redirects=False above, a 3xx lands here too
                        # rather than being followed with the request re-sent.
                        _t = await _epe_text_capped(resp)
                        logger.warning("epe_ollama_pull: Ollama HTTP %s: %s",
                                       resp.status, _t[:200])
                        await response.write(json.dumps(
                            {"error": "Ollama returned HTTP %d" % resp.status}
                        ).encode() + b"\n")
                    else:
                        async for line in resp.content:
                            line = line.strip()
                            if line:
                                await response.write(line + b"\n")
        except (ConnectionResetError, ConnectionError, asyncio.CancelledError):
            # The BROWSER went away, not Ollama. Writing an error line into a
            # dead transport raises again, and that second raise escaped to
            # the outer handler, which returned a web.json_response for a
            # request whose StreamResponse was already prepared — a second
            # response over a chunked body already on the wire. It also read
            # as "Ollama could not be reached" in the log, sending anyone
            # debugging a proxy to look in the wrong place.
            return response
        except Exception as e:
            # `str(e)` here streamed "Cannot connect to host 192.168.1.50:11434
            # ssl:default [Connect call failed …]" straight into the browser's
            # NDJSON — the Ollama host, its port and the OS error text.
            logger.warning("epe_ollama_pull: %s: %s", type(e).__name__, e)
            _msg, _ = _epe_upstream_reason(e, "Ollama")
            try:
                await response.write(
                    json.dumps({"error": _msg}).encode() + b"\n"
                )
            except (ConnectionResetError, ConnectionError):
                return response

        try:
            await response.write_eof()
        except (ConnectionResetError, ConnectionError):
            pass
        return response

    except Exception as e:
        logger.error(f"Error in epe_ollama_pull: {e}", exc_info=True)
        # Past prepare() the response is committed. Handing aiohttp a second
        # one for the same request is what left the browser's fetch promise
        # unsettled, with the editor stuck in "streaming" until a reload. The
        # generate proxy has carried this reasoning since round 14; its twin
        # here did not.
        try:
            if response.prepared:
                return response
        except Exception:
            pass
        return web.json_response({"error": "Internal error — see the ComfyUI server log"}, status=500)


@routes.post("/epe/ollama/generate-image")
@_epe_guard
async def epe_ollama_generate_image(request):
    """
    Generate an image prompt from an uploaded image (a data: URL) using Ollama.
    POST body: { "imageUrl": str, "ollamaModel": str, "ollamaUrl": str }
    Returns: { "prompt": str }
    """
    try:
        body = await _epe_json_object(request)
        if body is None:
            return web.json_response(
                {"error": "request body must be a JSON object"}, status=400)
        image_url  = _epe_s(body.get("imageUrl")).strip()
        model_name = _epe_s(body.get("ollamaModel")).strip()
        ollama_url = _epe_normalize_ollama_url(body.get("ollamaUrl", "http://localhost:11434"))
        _u_err = await _epe_dns_check_msg(_epe_check_ollama_url, ollama_url)
        if _u_err:
            return web.json_response({"error": _u_err}, status=400)

        if not image_url:
            return web.json_response({"error": "Missing imageUrl"}, status=400)
        if not model_name:
            return web.json_response({"error": "Missing ollamaModel"}, status=400)

        # Only inline uploads. This route never fetches a URL.
        img_b64 = ""
        if image_url.startswith("data:"):
            # data:image/...;base64,<data>
            try:
                img_b64 = image_url.split(",", 1)[1]
            except IndexError:
                return web.json_response({"error": "Invalid data URL"}, status=400)
            if len(img_b64) > _EPE_MAX_IMAGE_B64:
                return web.json_response({"error": "Image too large"}, status=413)
        else:
            return web.json_response(
                {"error": "imageUrl must be a data: URL"}, status=400)

        # Build Ollama message with image
        payload = {
            "model":   model_name,
            "messages": [{
                "role":    "user",
                "content": _build_image_system_prompt(body.get("style"), body.get("lengthSlider"), body.get("focusSlider"), bool(body.get("styleOverride"))),
                "images":  [img_b64],
            }],
            "stream":  False,
            "options": {"temperature": 0.5, "num_ctx": 8192},
            "think":   False,
        }

        result = ""
        try:
            async with _epe_ollama_session() as session:
                async with session.post(
                    f"{ollama_url}/api/chat",
                    json=payload,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=300),
                ) as resp:
                    if resp.status != 200:
                        return web.json_response(
                            {"error": f"Ollama returned HTTP {resp.status}"}, status=502
                        )
                    data   = await _epe_json_capped(resp)
                    result = _epe_message_content(data)
        except Exception as e:
            # Was f"Ollama request error: {e}" — host, port and OS error text
            # in the browser. A reply past the 32 MB JSON cap is a 413.
            return _epe_upstream_error("epe_ollama_generate_image", e, "Ollama")

        # Strip <think> blocks — if nothing remains, fall back to the first
        # block's content. Linear scanners: the regexes these replace are
        # quadratic on unbalanced tags and ran on the event loop.
        stripped = _epe_strip_think(result).strip()
        if not stripped:
            stripped = _epe_first_think_body(result).strip()
        result = stripped

        if not result:
            return web.json_response({"error": "Ollama returned empty response"}, status=502)

        logger.info(f"epe_ollama_generate_image: success ({len(result)} chars)")
        return web.json_response({"prompt": result})

    except Exception as e:
        logger.error(f"Error in epe_ollama_generate_image: {e}", exc_info=True)
        return web.json_response({"error": "Internal error — see the ComfyUI server log"}, status=500)


@routes.post("/epe/ollama/generate-video-file")
@_epe_guard
async def epe_ollama_generate_video_file(request):
    """
    Generate a video prompt from a base64-encoded local video file.
    POST body: { "videoData": "data:video/...;base64,...", "ollamaModel": str, "ollamaUrl": str }
    Returns: { "prompt": str }
    """
    try:
        body       = await _epe_json_object(request)
        if body is None:
            return web.json_response(
                {"error": "request body must be a JSON object"}, status=400)
        video_data = _epe_s(body.get("videoData")).strip()
        # 400 MB was unreachable: ComfyUI's client_max_size refuses the
        # request long before that, and request.json() has already read and
        # decoded the whole body on the event loop by the time this runs. This
        # ceiling can actually fire, and it is what the route can really
        # handle — 32 MB of base64 is a ~24 MB clip.
        if len(video_data) > _EPE_MAX_VIDEO_DATA_B64:
            return web.json_response({"error": "Video too large"}, status=413)
        model_name = _epe_s(body.get("ollamaModel")).strip()
        ollama_url = _epe_normalize_ollama_url(body.get("ollamaUrl", "http://localhost:11434"))
        _u_err = await _epe_dns_check_msg(_epe_check_ollama_url, ollama_url)
        if _u_err:
            return web.json_response({"error": _u_err}, status=400)

        if not video_data:
            return web.json_response({"error": "Missing videoData"}, status=400)
        if not model_name:
            return web.json_response({"error": "Missing ollamaModel"}, status=400)

        # Decode and write off the event loop. ~300 MB of base64 is most of
        # a second to decode and as long again to write, and this route was
        # the one video path the streaming rewrite missed. The cleanup
        # matters more than the timing: ComfyUI's input directory is the
        # user's own image folder, and a write that failed partway used to
        # leave the fragment sitting in it.
        # Staging in EPE's own scratch dir — see _epe_tmp_dir().
        tmp_dir      = _epe_tmp_dir()
        # The filesystem pool: a makedirs against a dead mount blocks for the
        # mount timeout and cannot be cancelled, so it is kept away from both
        # the video workers and the DNS workers.
        await asyncio.get_running_loop().run_in_executor(
            _EPE_FS_POOL, functools.partial(os.makedirs, tmp_dir, exist_ok=True))
        vid_filename = f"epe_vf_{uuid.uuid4().hex[:12]}.mp4"
        vid_path     = os.path.join(tmp_dir, vid_filename)

        def _decode_and_write():
            _header, _b64 = video_data.split(",", 1)
            _bytes = base64.b64decode(_b64)
            if len(_bytes) > _EPE_MAX_VIDEO_BYTES:
                raise _EpeTooLarge(
                    f"video exceeded {_EPE_MAX_VIDEO_BYTES // (1024 * 1024)} MB")
            with open(vid_path, "wb") as f:
                f.write(_bytes)

        # Extract frames using same tiered logic as generate-video
        def _extract_frames_local(path):
            try:
                import av
                import io as _io
            except ImportError:
                raise _EpeAvMissing(
                    "PyAV (av) is not installed on the ComfyUI server — "
                    "install it to enable video prompts")

            def _calc_num_frames(duration_secs):
                if duration_secs <= 0:
                    return 10
                fps2 = int(duration_secs * 2)
                if duration_secs < 6:
                    return max(fps2, 15)
                elif duration_secs <= 10:
                    return max(fps2, 20)
                elif duration_secs <= 20:
                    return max(fps2, 20)
                elif duration_secs <= 60:
                    return min(fps2, 40)
                elif duration_secs <= 120:
                    t = (duration_secs - 60) / 60.0
                    return int(40 + t * (80 - 40))
                else:
                    return 80

            frames_b64 = []
            container = None
            try:
                container    = av.open(path)
                # `.video[0]` on a file with no video stream raises
                # IndexError, which the except below turns into "frame
                # extraction error" while leaving the container OPEN. On
                # Windows an open handle makes the os.remove in
                # _epe_run_then_unlink fail, the retry loop burns 5 x 0.2s in
                # a pool worker, and the downloaded video then stays in the
                # user's image directory permanently.
                if not container.streams.video:
                    raise _EpeAvMissing("the file contains no video stream")
                stream       = container.streams.video[0]
                total_frames = stream.frames or 0
                fps          = float(stream.average_rate or 25)
                duration_secs = 0.0
                if stream.duration and stream.time_base:
                    duration_secs = float(stream.duration * stream.time_base)
                elif total_frames > 0 and fps > 0:
                    duration_secs = total_frames / fps
                if total_frames <= 0:
                    total_frames = int(duration_secs * fps) or 100

                if duration_secs > _EPE_MAX_VIDEO_SECONDS:
                    raise _EpeAvMissing(
                        "the video is longer than %d minutes — trim it first"
                        % (_EPE_MAX_VIDEO_SECONDS // 60))
                n       = _calc_num_frames(duration_secs)
                targets = set(int(i * total_frames / n) for i in range(n))

                # Past the last target there is nothing left to collect, so
                # keep decoding and you are burning a pool worker for nothing.
                # A container that understates its length puts every target
                # inside the first hundred frames; without this the loop then
                # walked the rest of the file — hours of it, at 512 MB of low
                # bitrate — in a worker that a disconnecting client cannot
                # stop and that holds the staged file from being unlinked.
                _last_target = max(targets) if targets else 0
                idx = 0
                for frame in container.decode(video=0):
                    if len(frames_b64) >= n or idx > _last_target:
                        break
                    if idx >= _EPE_MAX_DECODE_FRAMES:
                        logger.warning(
                            "epe: frame walk hit the %d-frame ceiling",
                            _EPE_MAX_DECODE_FRAMES)
                        break
                    if idx in targets:
                        img = frame.to_image()
                        w, h = img.size
                        if w > 512:
                            img = img.resize((512, int(h * 512 / w)))
                        buf = _io.BytesIO()
                        img.save(buf, format="JPEG", quality=85)
                        frames_b64.append(base64.b64encode(buf.getvalue()).decode())
                    idx += 1
            except _EpeAvMissing:
                raise
            except Exception as e:
                logger.warning(f"epe_ollama_generate_video_file: frame extraction error: {e}")
            finally:
                if container is not None:
                    try:
                        container.close()
                    except Exception:
                        pass
            return frames_b64

        def _write_extract_unlink(_path):
            # ONE job: the file is created, used and deleted without the
            # request coroutine ever being responsible for it. A client
            # disconnect raises CancelledError — a BaseException, which the
            # handler's except clauses never caught — and the worker thread
            # cannot be stopped, so anything the handler tried to clean up
            # afterwards was cleaning up a file the worker had not written
            # yet. Ownership belongs here.
            _decode_and_write()
            return _extract_frames_local(_path)

        try:
            frames_b64 = await asyncio.get_running_loop().run_in_executor(
                _EPE_POOL, _epe_run_then_unlink, _write_extract_unlink, vid_path)
        except _EpeTooLarge as e:
            return web.json_response({"error": str(e)}, status=413)
        except _EpeAvMissing as e:
            return web.json_response({"error": str(e)}, status=422)
        except (ValueError, TypeError, base64.binascii.Error) as e:
            # Not str(e). The messages are benign today, but PyAV's
            # InvalidDataError subclasses ValueError and carries the absolute
            # staged path — and _epe_upstream_reason's docstring states the
            # policy every other handler follows: nothing derived from an
            # exception's text reaches the caller.
            logger.warning("epe_ollama_generate_video_file: bad videoData: %s: %s",
                           type(e).__name__, e)
            return web.json_response({"error": "Invalid video data"}, status=400)
        # No sweep here. The WORKER, not the handler,
        # creates it (_decode_and_write runs inside _write_extract_unlink), so
        # a job cancelled while queued wrote nothing at all — and any job that
        # did start is cleaned up by _epe_run_then_unlink's own finally.

        if not frames_b64:
            return web.json_response({"error": "Could not extract frames from video"}, status=422)

        frame_labels = "\n".join([f"[Frame {i+1} of {len(frames_b64)}]" for i in range(len(frames_b64))])
        content_text = f"These are {len(frames_b64)} evenly-spaced frames from a video clip:\n{frame_labels}\n\n{_build_video_system_prompt(body.get('style'), body.get('lengthSlider'), body.get('focusSlider'), bool(body.get('styleOverride')))}"

        payload = {
            "model":   model_name,
            "messages": [{
                "role":    "user",
                "content": content_text,
                "images":  frames_b64,
            }],
            "stream":  False,
            "think":   False,
            "options": {"temperature": 0.3, "num_ctx": max(16384, len(frames_b64) * 1200)},
        }

        result = ""
        try:
            async with _epe_ollama_session() as session:
                async with session.post(
                    f"{ollama_url}/api/chat",
                    json=payload,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=300),
                ) as resp:
                    if resp.status != 200:
                        return web.json_response({"error": f"Ollama returned HTTP {resp.status}"}, status=502)
                    data   = await _epe_json_capped(resp)
                    result = _epe_message_content(data)
        except Exception as e:
            return _epe_upstream_error("epe_ollama_generate_video_file", e, "Ollama")

        # Linear scanners — see _epe_strip_think.
        stripped = _epe_strip_think(result).strip()
        if not stripped:
            stripped = _epe_first_think_body(result).strip()
        result = stripped

        if not result:
            return web.json_response({"error": "Ollama returned empty response"}, status=502)

        logger.info(f"epe_ollama_generate_video_file: success ({len(result)} chars)")
        return web.json_response({"prompt": result})

    except Exception as e:
        logger.error(f"Error in epe_ollama_generate_video_file: {e}", exc_info=True)
        return web.json_response({"error": "Internal error — see the ComfyUI server log"}, status=500)


def _epe_live_pools():
    """Every pool this process actually holds, rebuilt ones included.

    `_epe_on_shutdown` and the atexit hook used to iterate the module-level
    names, which still point at whatever the FIRST import created — so a pool
    that `_epe_singleton` rebuilt after an earlier shutdown was never stopped,
    and the one that got stopped was one nobody was using.
    """
    _pools = []
    for _n in list(getattr(_EPE_HOLDER, "_epe_singleton_names", ())):
        _p = getattr(_EPE_HOLDER, _n, None)
        if _p is not None and hasattr(_p, "shutdown") and _p not in _pools:
            _pools.append(_p)
    for _p in (_EPE_DNS_POOL, _EPE_POOL, _EPE_FS_POOL):
        if _p not in _pools:
            _pools.append(_p)
    return _pools


async def _epe_on_shutdown(_app=None):
    """Server shutdown: stop EPE's thread pools so queued work is dropped rather than run against a dying interpreter. A
    lookup already stuck inside the OS resolver cannot be cancelled — but
    with cancel_futures=True nothing new starts behind it.
    """
    # Set the closing flag FIRST so a request that races the shutdown is
    # refused rather than handed a rebuilt pool.
    _EPE_HOLDER._epe_closing = True
    # From the HOLDER, not from the module globals — see _epe_live_pools.
    for _pool in _epe_live_pools():
        try:
            _pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass


def _epe_reap_at_exit():
    """Poll anything still in _EPE_SPAWNED so it is not left <defunct>.

    _epe_reap_spawned runs only from _epe_try_start_ollama, i.e. only on the
    NEXT auto-start attempt — which only happens when Ollama is found not
    running. A spawn that exits immediately (the usual case: the port is
    already bound) and is then followed by the user starting Ollama by hand is
    never polled again, and stays a zombie for the life of the process.
    """
    try:
        with _EPE_SPAWN_LOCK:
            _epe_reap_spawned()
    except Exception:
        pass


def _epe_atexit_cleanup():
    """Last resort: stop the pools so a stuck DNS thread cannot hold the
    interpreter open. ComfyUI exits on KeyboardInterrupt without ever calling
    runner.cleanup(), so neither aiohttp signal below is guaranteed to fire —
    this one does. The pools ONLY: there is no shared session to close.

    And be honest about the pools too. CPython runs
    threading._shutdown — which JOINS every non-daemon pool worker — BEFORE
    it calls the atexit hooks, so by the time this runs the join has already
    finished. Measured: with one DNS worker wedged for 15 s, this hook fires
    at +14.70 s and finds the pool already shut down. `shutdown(wait=False,
    cancel_futures=True)` drops QUEUED items, which is worth doing; it cannot
    shorten a getaddrinfo already in flight. Making that true would mean not
    using a ThreadPoolExecutor for uncancellable DNS at all."""
    _epe_reap_at_exit()
    # From the HOLDER, not from the module globals — see _epe_live_pools.
    for _pool in _epe_live_pools():
        try:
            _pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass


if not _EPE_ALREADY_REGISTERED:
    # Sweep any orphaned staged videos from the last run. Only on the FIRST
    # import — a re-import (registry + clone, or ComfyUI-Manager reload) may
    # happen while a live request is writing epe_tmp/epe_vf_*.mp4, and an
    # unconditional sweep would unlink a file the request still holds open.
    try:
        _epe_sweep_tmp_dir()
    except Exception as _e:
        logger.warning(f"epe: import-time video-scratch sweep failed: {_e}")
    try:
        # on_cleanup ONLY. The note above is right that aiohttp fires
        # on_shutdown before draining in-flight handlers — and then
        # registered the pool-stopping callback on it
        # anyway, arguing idempotence. Idempotence is not the property that
        # matters here; ORDERING is. Firing early gives every in-flight
        # handler "cannot schedule new futures after shutdown", and the staged
        # video's cleanup then takes its "pool down, leaving staged file" branch — so a partial .mp4 stays in
        # the user's image directory for good, which is the outcome the
        # 140 lines around it exist to prevent. atexit is still what
        # actually runs under stock ComfyUI.
        PromptServer.instance.app.on_cleanup.append(_epe_on_shutdown)
    except Exception:
        logger.warning("epe: could not register shutdown cleanup")

    try:
        import atexit as _epe_atexit
        _epe_atexit.register(_epe_atexit_cleanup)
    except Exception:
        pass

    # Mark registration complete. A second import (registry + clone, or a
    # ComfyUI-Manager reload) will see this and skip route decoration,
    # on_cleanup, and atexit — reusing the pools from the
    # first import instead.
    _EPE_HOLDER._registered = True
    logger.info("EPE API routes registered")
else:
    logger.info("EPE api.py re-imported — reusing pools from first import (no duplicate routes)")
