"""The only place that opens SMTP connections (SEC-006, SEC-010).

Sending and both connection tests go through ``open_smtp``, so the TLS and address rules
cannot be avoided by choosing another endpoint.
"""
from __future__ import annotations

import ipaddress
import logging
import smtplib
import socket
import ssl
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

logger = logging.getLogger(__name__)

STANDARD_PORTS = frozenset({25, 465, 587, 2525})
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class SmtpPolicyError(ValueError):
    """The configured server is refused by the security policy; the text is safe to show."""


def _host_key(value: Any) -> str:
    host = str(value or "").strip().strip("'\"").strip().strip("[]").rstrip(".").lower()
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return host


def _parse_entry(entry: str) -> tuple[str, int | None]:
    text = str(entry or "").strip()
    host, port = text, ""
    if text.startswith("["):
        host, _, rest = text[1:].partition("]")
        port = rest.removeprefix(":")
    elif text.count(":") == 1:
        host, _, port = text.partition(":")
    if port and not (port.isdigit() and 1 <= int(port) <= 65535):
        raise RuntimeError(f"SMTP_ALLOWED_HOSTS: nieprawidłowy port we wpisie {text!r}.")
    if not host or "/" in host or "*" in host:
        raise RuntimeError(f"SMTP_ALLOWED_HOSTS: nieprawidłowy wpis {text!r}; podaj host albo host:port.")
    return _host_key(host), int(port) if port else None


@dataclass(frozen=True)
class SmtpPolicy:
    # Entries of SMTP_ALLOWED_HOSTS: when set, no other host can be used.
    allowed: tuple[tuple[str, int | None], ...] = ()
    # Server from the environment: only someone who controls the deployment can set it.
    deployment: tuple[tuple[str, int | None], ...] = ()
    ca_file: str = ""
    verify_tls: bool = True
    production: bool = False

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> "SmtpPolicy":
        production = str(config.get("ENV") or "").strip().lower() == "production"
        host = _host_key(config.get("SMTP_HOST"))
        return cls(
            allowed=tuple(_parse_entry(item) for item in config.get("SMTP_ALLOWED_HOSTS") or ()),
            deployment=((host, int(config.get("SMTP_PORT") or 587)),) if host else (),
            ca_file=str(config.get("SMTP_CA_FILE") or "").strip(),
            verify_tls=production or bool(config.get("SMTP_TLS_VERIFY", True)),
            production=production,
        )

    @staticmethod
    def _listed(entries, host: str, port: int) -> bool:
        return any(
            host == name and (port == allowed_port if allowed_port else port in STANDARD_PORTS)
            for name, allowed_port in entries
        )

    def is_trusted(self, host: str, port: int) -> bool:
        return self._listed((*self.allowed, *self.deployment), _host_key(host), port)

    def check_target(self, host: str, port: int) -> None:
        """Rules that need no DNS lookup; used when settings are saved and before connecting."""
        if self.is_trusted(host, port):
            return
        if self.allowed:
            raise SmtpPolicyError("Tego serwera SMTP lub portu nie ma na liście dozwolonych. Skontaktuj się z administratorem.")
        if port not in STANDARD_PORTS:
            raise SmtpPolicyError("Niedozwolony port SMTP. Użyj portu 25, 465, 587 lub 2525.")
        try:
            address = ipaddress.ip_address(_host_key(host))
        except ValueError:
            return
        if not is_public_address(address):
            raise SmtpPolicyError(PRIVATE_MESSAGE)

    def check_encryption(self, host: str, port: int, *, encrypted: bool, has_credentials: bool) -> None:
        if encrypted or not self.production:
            return
        if has_credentials:
            raise SmtpPolicyError("Logowanie do SMTP wymaga szyfrowania. Wybierz STARTTLS albo SSL/TLS.")
        if not self.is_trusted(host, port):
            raise SmtpPolicyError("Wysyłka bez szyfrowania jest dozwolona tylko dla serwerów z listy dozwolonych.")

    def resolve(self, host: str, port: int) -> list[tuple[int, str]]:
        """Checked addresses to connect to. The name is not looked up again (DNS rebinding)."""
        self.check_target(host, port)
        found = socket.getaddrinfo(str(host).strip("[]"), port, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys((item[0], str(item[4][0])) for item in found
                                       if item[0] in {socket.AF_INET, socket.AF_INET6}))
        if not addresses:
            raise socket.gaierror("no usable address")
        if not self.is_trusted(host, port) and not all(
            is_public_address(ipaddress.ip_address(address)) for _, address in addresses
        ):
            raise SmtpPolicyError(PRIVATE_MESSAGE)
        return addresses

    def tls_context(self) -> ssl.SSLContext:
        context = ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        if self.ca_file:
            context.load_verify_locations(cafile=self.ca_file)
        if not self.verify_tls:
            logger.warning("smtp_tls_verification_disabled")
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        return context


PRIVATE_MESSAGE = (
    "Adres serwera SMTP należy do sieci wewnętrznej. "
    "Administrator musi dopisać go do listy dozwolonych serwerów (SMTP_ALLOWED_HOSTS)."
)


def is_public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether an address is on the internet, also when IPv4 is wrapped in IPv6."""
    if isinstance(address, ipaddress.IPv6Address):
        inner = address.ipv4_mapped or address.sixtofour or (address.teredo[1] if address.teredo else None)
        if inner is None and address in _NAT64:
            inner = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        if inner is not None:
            return is_public_address(inner)
        if address.scope_id:
            return False
    return address.is_global and not (address.is_multicast or address.is_reserved or address.is_unspecified)


def current_policy() -> SmtpPolicy:
    from flask import current_app, has_app_context

    if has_app_context():
        return SmtpPolicy.from_config(current_app.config)
    from config import Config

    return SmtpPolicy.from_config({key: getattr(Config, key) for key in dir(Config) if key.isupper()})


def validate_smtp_configuration(config: Mapping[str, Any]) -> None:
    """Startup check: stop on settings that would silently weaken or break delivery."""
    policy = SmtpPolicy.from_config(config)
    if policy.production and not config.get("SMTP_TLS_VERIFY", True):
        raise RuntimeError("SMTP_TLS_VERIFY cannot be disabled in production. Use SMTP_CA_FILE for a private CA.")
    if policy.ca_file:
        if not Path(policy.ca_file).is_file():
            raise RuntimeError("SMTP_CA_FILE does not point to a file.")
        try:
            policy.tls_context()
        except (ssl.SSLError, OSError) as exc:
            raise RuntimeError("SMTP_CA_FILE is not a valid PEM certificate file.") from exc


class _PinnedConnection:
    """Connects to the checked addresses instead of looking the host name up again."""

    pinned_addresses: list[tuple[int, str]]

    def _open_socket(self, port: int, timeout: float) -> socket.socket:
        error: OSError | None = None
        for _, address in self.pinned_addresses:
            try:
                return socket.create_connection((address, port), timeout)
            except OSError as exc:
                error = exc
        raise error or OSError("no address")


class PinnedSMTP(_PinnedConnection, smtplib.SMTP):
    def __init__(self, host: str, port: int, *, addresses, timeout: float) -> None:
        self.pinned_addresses = addresses
        super().__init__(host, port, timeout=timeout)

    def _get_socket(self, host, port, timeout):
        return self._open_socket(port, timeout)


class PinnedSMTPSSL(_PinnedConnection, smtplib.SMTP_SSL):
    def __init__(self, host: str, port: int, *, addresses, timeout: float, context: ssl.SSLContext) -> None:
        self.pinned_addresses = addresses
        super().__init__(host, port, timeout=timeout, context=context)

    def _get_socket(self, host, port, timeout):
        connection = self._open_socket(port, timeout)
        try:
            return self.context.wrap_socket(connection, server_hostname=self._host)
        except BaseException:
            connection.close()
            raise


def open_smtp(
    host: str,
    port: int,
    *,
    use_tls: bool,
    use_ssl: bool,
    user: str = "",
    password: str = "",
    timeout: float = 10,
    policy: SmtpPolicy | None = None,
) -> smtplib.SMTP:
    """Return a ready connection: checked address, verified TLS, logged in when credentials exist.

    A server without STARTTLS raises ``SMTPNotSupportedError``; there is no plain-text fallback.
    """
    policy = policy or current_policy()
    host = str(host or "").strip().strip("[]")
    policy.check_encryption(host, port, encrypted=bool(use_ssl or use_tls), has_credentials=bool(user and password))
    addresses = policy.resolve(host, port)
    if use_ssl:
        smtp = PinnedSMTPSSL(host, port, addresses=addresses, timeout=timeout, context=policy.tls_context())
    else:
        smtp = PinnedSMTP(host, port, addresses=addresses, timeout=timeout)
    try:
        smtp.ehlo()
        if use_tls and not use_ssl:
            smtp.starttls(context=policy.tls_context())
            smtp.ehlo()
        if user and password:
            smtp.login(user, password)
        return smtp
    except BaseException:
        smtp.close()
        raise
