"""Free mailbox checks: MX lookup and an SMTP ``RCPT TO`` probe.

Nothing is ever sent. A probe opens a session, says ``EHLO``, ``MAIL FROM:<>``,
asks ``RCPT TO`` for a handful of addresses and then ``QUIT``s before ``DATA``.

Politeness:

* one session at a time per MX host, at least ``MIN_HOST_INTERVAL`` apart;
* at most ``MAX_SESSIONS`` sessions across the process;
* short connect/read timeouts and at most ``MAX_RCPT_PER_SESSION`` recipients.

Outbound port 25 is blocked on many hosts (Railway Free/Trial/Hobby plans,
most sandboxes, residential ISPs). :func:`port25_available` detects that once
and caches the answer, so callers fall back to pattern-only results instead of
waiting on timeouts for every lead.
"""

from __future__ import annotations

import logging
import os
import secrets
import smtplib
import socket
import threading
import time
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

SMTP_TIMEOUT = float(os.getenv("MARK_SMTP_TIMEOUT", "8"))
MIN_HOST_INTERVAL = float(os.getenv("MARK_SMTP_HOST_INTERVAL", "1.5"))
MAX_SESSIONS = max(1, int(os.getenv("MARK_SMTP_MAX_SESSIONS", "3")))
MAX_RCPT_PER_SESSION = 6
#: How long a "port 25 is blocked here" (or "open") verdict is trusted.
PORT25_TTL_SECONDS = 30 * 60
MX_TTL_SECONDS = 6 * 60 * 60
#: Well-run MX hosts used only to learn whether *we* can reach port 25 at all.
_REACHABILITY_HOSTS = ("gmail-smtp-in.l.google.com", "mx1.mail.icloud.com")

ACCEPT = "accept"
REJECT = "reject"
UNKNOWN = "unknown"


def network_disabled() -> bool:
    return os.environ.get("MARK_DISABLE_CONTACT_NETWORK") == "1"


def smtp_enabled() -> bool:
    return os.environ.get("MARK_SMTP_VERIFY", "1") not in {"0", "false", "no", "off"}


def helo_name() -> str:
    return os.environ.get("MARK_SMTP_HELO") or socket.getfqdn() or "localhost"


def mail_from() -> str:
    # Null reverse-path, as used for bounces. Accepted by nearly every MX.
    return os.environ.get("MARK_SMTP_MAIL_FROM", "")


# --------------------------------------------------------------------------- MX


_mx_cache: dict[str, tuple[float, list[str]]] = {}
_mx_lock = threading.Lock()


def _mx_dnspython(domain: str) -> list[str] | None:
    """MX hosts via the system resolver. ``None`` means "could not tell"."""
    try:
        import dns.resolver  # type: ignore
    except ImportError:
        return None
    try:
        answers = dns.resolver.resolve(domain, "MX", lifetime=4)
    except dns.resolver.NXDOMAIN:
        return []
    except Exception:
        # NoAnswer is also returned by broken/filtered resolvers (some sandboxes
        # answer nothing for MX at all), so let DNS-over-HTTPS have a look.
        return None
    hosts = sorted(
        ((int(r.preference), str(r.exchange).rstrip(".").lower()) for r in answers),
        key=lambda item: item[0],
    )
    return [h for _p, h in hosts if h and h != "."]


def _mx_doh(domain: str) -> list[str] | None:
    """MX hosts via public DNS-over-HTTPS (free, no key)."""
    import httpx

    for url in ("https://cloudflare-dns.com/dns-query", "https://dns.google/resolve"):
        try:
            resp = httpx.get(
                url,
                params={"name": domain, "type": "MX"},
                headers={"accept": "application/dns-json"},
                timeout=5,
            )
            data = resp.json()
        except Exception:
            continue
        status = data.get("Status")
        if status == 3:  # NXDOMAIN
            return []
        if status != 0:
            continue
        hosts = []
        for answer in data.get("Answer") or []:
            if answer.get("type") != 15:
                continue
            parts = str(answer.get("data") or "").split()
            if len(parts) == 2:
                try:
                    hosts.append((int(parts[0]), parts[1].rstrip(".").lower()))
                except ValueError:
                    continue
        hosts.sort(key=lambda item: item[0])
        return [h for _p, h in hosts if h and h != "."]
    return None


def resolve_mx(domain: str) -> list[str]:
    """Mail exchangers for ``domain``, best first. Empty when it takes no mail."""
    host = (domain or "").strip().lower().removeprefix("www.")
    if not host or network_disabled():
        return []
    now = time.monotonic()
    with _mx_lock:
        hit = _mx_cache.get(host)
        if hit and now - hit[0] < MX_TTL_SECONDS:
            return list(hit[1])
    hosts = _mx_dnspython(host)
    if not hosts:
        doh = _mx_doh(host)
        if doh is not None:
            hosts = doh
    hosts = hosts or []
    with _mx_lock:
        _mx_cache[host] = (now, hosts)
    return list(hosts)


# ----------------------------------------------------------------------- port 25


_port25: tuple[float, bool] | None = None
_port25_lock = threading.Lock()


def _banner_ok(host: str, timeout: float) -> bool:
    try:
        with socket.create_connection((host, 25), timeout=timeout) as sock:
            sock.settimeout(timeout)
            banner = sock.recv(512)
            return banner.startswith(b"220")
    except Exception:
        return False


def port25_available(*, force: bool = False) -> bool:
    """Whether this process can hold an SMTP conversation on port 25.

    A TCP connect alone is not enough: some networks accept the connection and
    then never speak, so we wait for the ``220`` greeting.
    """
    global _port25
    if network_disabled() or not smtp_enabled():
        return False
    now = time.monotonic()
    with _port25_lock:
        if not force and _port25 and now - _port25[0] < PORT25_TTL_SECONDS:
            return _port25[1]
        ok = any(_banner_ok(h, min(SMTP_TIMEOUT, 6)) for h in _REACHABILITY_HOSTS)
        _port25 = (now, ok)
        log = logger.info if ok else logger.warning
        log("smtp.port25 %s", "reachable" if ok else "blocked: mailbox checks fall back to pattern-only")
        return ok


def reset_state() -> None:
    """Forget cached MX / port-25 verdicts (tests)."""
    global _port25
    with _mx_lock:
        _mx_cache.clear()
    with _port25_lock:
        _port25 = None
    with _host_lock:
        _host_last.clear()


# ------------------------------------------------------------------------- probe


_sessions = threading.BoundedSemaphore(MAX_SESSIONS)
_host_lock = threading.Lock()
_host_locks: dict[str, threading.Lock] = {}
_host_last: dict[str, float] = {}


def _lock_for(host: str) -> threading.Lock:
    with _host_lock:
        lock = _host_locks.get(host)
        if lock is None:
            lock = _host_locks[host] = threading.Lock()
        return lock


def classify(code: int | None) -> str:
    if code is None:
        return UNKNOWN
    if code in (250, 251):
        return ACCEPT
    if 500 <= code < 600:
        return REJECT
    return UNKNOWN  # 4xx greylisting / rate limits / temporary failures


@dataclass
class ProbeResult:
    mx_host: str = ""
    connected: bool = False
    codes: dict[str, int | None] = field(default_factory=dict)
    error: str = ""

    def verdict(self, address: str) -> str:
        return classify(self.codes.get(address.lower()))


#: Factory for the SMTP client, swapped out in tests.
SMTP_FACTORY = smtplib.SMTP


def probe(mx_hosts: list[str], addresses: list[str]) -> ProbeResult:
    """Ask the first reachable MX whether each address exists. Sends nothing."""
    result = ProbeResult()
    wanted = [a.lower() for a in addresses if a][:MAX_RCPT_PER_SESSION]
    if not wanted or not mx_hosts or network_disabled():
        result.error = "nothing to probe"
        return result
    for host in mx_hosts[:2]:
        lock = _lock_for(host)
        with _sessions, lock:
            wait = MIN_HOST_INTERVAL - (time.monotonic() - _host_last.get(host, 0.0))
            if wait > 0:
                time.sleep(wait)
            client = None
            try:
                client = SMTP_FACTORY(host, 25, timeout=SMTP_TIMEOUT)
                result.mx_host = host
                code, _msg = client.ehlo(helo_name())
                if not (200 <= code < 300):
                    client.helo(helo_name())
                code, msg = client.mail(mail_from())
                if code >= 400:
                    result.error = f"MAIL FROM refused {code}"
                    result.connected = True
                    return result
                result.connected = True
                for address in wanted:
                    try:
                        rcode, _rmsg = client.rcpt(address)
                    except smtplib.SMTPServerDisconnected:
                        result.codes[address] = None
                        break
                    result.codes[address] = rcode
                return result
            except Exception as exc:  # timeouts, refused, TLS-only, disconnects
                result.error = f"{type(exc).__name__}: {exc}"[:200]
            finally:
                _host_last[host] = time.monotonic()
                if client is not None:
                    try:
                        client.quit()
                    except Exception:
                        try:
                            client.close()
                        except Exception:
                            pass
    return result


def random_local() -> str:
    return "mk" + secrets.token_hex(6) + "x"


@dataclass
class DomainCheck:
    mx_hosts: list[str]
    reachable: bool
    catch_all: bool | None
    detail: str = ""


def check_domain(domain: str, mx_hosts: list[str] | None = None) -> DomainCheck:
    """Probe a random address to learn whether the domain accepts everything."""
    hosts = mx_hosts if mx_hosts is not None else resolve_mx(domain)
    if not hosts:
        return DomainCheck([], False, None, "no MX")
    fake = f"{random_local()}@{domain}"
    res = probe(hosts, [fake])
    if not res.connected:
        return DomainCheck(hosts, False, None, res.error or "could not connect")
    verdict = res.verdict(fake)
    if verdict == ACCEPT:
        return DomainCheck(hosts, True, True, f"{res.mx_host} accepted a random address")
    if verdict == REJECT:
        return DomainCheck(hosts, True, False, f"{res.mx_host} rejects unknown mailboxes")
    return DomainCheck(hosts, True, None, f"{res.mx_host} gave no clear answer")
