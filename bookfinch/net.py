"""Network: bounded requests, validated public destinations and safe downloads."""
import gzip
import io
import ipaddress
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import __version__
from .models import safe_url
from .settings import get_logger

log = get_logger()
TIMEOUT = 15
BACKOFF = (1.0, 2.5)
CACHE_TTL = 300
CACHE_MAX = 300
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024
STATE = {"google_key": "", "contact": "", "europeana_key": "", "core_key": ""}

_local = threading.local()
_cache, _cache_lock = {}, threading.Lock()


class Cancelled(Exception):
    pass


def user_agent():
    c = STATE["contact"].strip()
    return "Bookfinch/%s (free book search%s)" % (__version__, "; " + c if c else "")


def bind_cancel(event):
    _local.cancel = event


def current_cancel():
    return getattr(_local, "cancel", None)


def _cancelled():
    ev = current_cancel()
    return bool(ev and ev.is_set())


def _wait(seconds):
    ev = current_cancel()
    if ev:
        ev.wait(seconds)
    else:
        time.sleep(seconds)
    if _cancelled():
        raise Cancelled()


def describe_error(e):
    if isinstance(e, Cancelled):
        return "cancelled"
    if isinstance(e, urllib.error.HTTPError):
        return "HTTP error %s" % e.code
    if isinstance(e, ValueError):
        return str(e)
    if isinstance(e, (OSError, TimeoutError)):
        return "no connection or timed out"
    return type(e).__name__


def _validate_network_url(url):
    """Reject non-HTTP URLs and any hostname resolving to a non-global IP."""
    if not safe_url(url):
        raise ValueError("URL not allowed")
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.username is not None or parts.password is not None:
            raise ValueError("URL credentials are not allowed")
        host = parts.hostname
        if not host or host.endswith(".") is False and not host.strip():
            raise ValueError("Invalid URL host")
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        if not 1 <= port <= 65535:
            raise ValueError("Invalid URL port")
        try:
            addresses = [ipaddress.ip_address(host.split("%", 1)[0])]
        except ValueError:
            answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            addresses = [ipaddress.ip_address(answer[4][0].split("%", 1)[0]) for answer in answers]
        if not addresses or any(not address.is_global for address in addresses):
            raise ValueError("Private or non-public network destinations are not allowed")
    except (socket.gaierror, UnicodeError) as exc:
        raise ValueError("Unable to validate URL host") from exc
    return True


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_network_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener():
    return urllib.request.build_opener(_SafeRedirectHandler())


def _read_limited(stream, limit, label):
    chunks, total = [], 0
    while True:
        chunk = stream.read(min(65536, limit + 1 - total))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ValueError("%s exceeds the %d-byte safety limit" % (label, limit))
        chunks.append(chunk)
    return b"".join(chunks)


def get_json(url, headers=None, use_cache=True):
    return json.loads(get_bytes(url, headers, use_cache).decode("utf-8", "replace"))


def get_text(url, headers=None, use_cache=True):
    return get_bytes(url, headers, use_cache).decode("utf-8", "replace")


def get_bytes(url, headers=None, use_cache=True):
    _validate_network_url(url)
    key = (url, tuple(sorted((headers or {}).items())))
    if use_cache:
        with _cache_lock:
            hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_TTL:
            return hit[1]
    hdrs = {"User-Agent": user_agent(), "Accept-Encoding": "gzip"}
    hdrs.update(headers or {})
    attempt = 0
    while True:
        if _cancelled():
            raise Cancelled()
        try:
            with _opener().open(urllib.request.Request(url, headers=hdrs), timeout=TIMEOUT) as r:
                if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
                    with gzip.GzipFile(fileobj=r) as gz:
                        data = _read_limited(gz, MAX_RESPONSE_BYTES, "Response")
                else:
                    length = r.headers.get("Content-Length")
                    if length and int(length) > MAX_RESPONSE_BYTES:
                        raise ValueError("Response exceeds the %d-byte safety limit" % MAX_RESPONSE_BYTES)
                    data = _read_limited(r, MAX_RESPONSE_BYTES, "Response")
            break
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < len(BACKOFF):
                delay = BACKOFF[attempt]
                ra = e.headers.get("Retry-After") if e.headers else None
                if ra and ra.strip().isdigit():
                    delay = min(max(delay, int(ra)), 8)
                attempt += 1
                _wait(delay)
                continue
            raise
    with _cache_lock:
        if len(_cache) >= CACHE_MAX:
            for k in sorted(_cache, key=lambda k: _cache[k][0])[:CACHE_MAX // 4]:
                del _cache[k]
        _cache[key] = (time.time(), data)
    return data


def check_head(ext, chunk):
    head = chunk.lstrip()[:20].lower()
    if ext != "html" and head.startswith((b"<!doctype html", b"<html")):
        raise ValueError("The server returned a web page instead of the book")
    if ext in ("epub", "zip") and chunk[:2] != b"PK":
        raise ValueError("The file is not a valid EPUB/ZIP")
    if ext == "pdf" and b"%PDF" not in chunk[:1024]:
        raise ValueError("The file is not a valid PDF")
    if ext == "djvu" and not chunk.startswith(b"AT&T"):
        raise ValueError("The file is not a valid DjVu")


def download(url, path, ext, progress=None, cancel=None):
    """Download a validated public URL to path, enforcing a hard size limit."""
    _validate_network_url(url)
    tmp = path + ".part"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": user_agent()})
        with _opener().open(req, timeout=30) as r, open(tmp, "wb") as f:
            length = r.headers.get("Content-Length")
            total = int(length) if length and length.isdigit() else 0
            if total > MAX_DOWNLOAD_BYTES:
                raise ValueError("Download exceeds the %d-byte safety limit" % MAX_DOWNLOAD_BYTES)
            done, first = 0, True
            while True:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                chunk = r.read(min(65536, MAX_DOWNLOAD_BYTES + 1 - done))
                if not chunk:
                    break
                done += len(chunk)
                if done > MAX_DOWNLOAD_BYTES:
                    raise ValueError("Download exceeds the %d-byte safety limit" % MAX_DOWNLOAD_BYTES)
                if first:
                    first = False
                    check_head(ext, chunk)
                f.write(chunk)
                if progress:
                    progress(done, total)
        if first:
            raise ValueError("Empty download")
        if total and done != total:
            raise ValueError("Incomplete download (%d of %d bytes)" % (done, total))
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
