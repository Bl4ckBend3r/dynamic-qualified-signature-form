"""SEC-006 / SEC-010: verified TLS and no access to unapproved mail servers."""
import contextlib
import datetime
import ipaddress
import smtplib
import socket
import ssl
import threading

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from services import smtp_transport
from services.mail_settings_service import MailSettingsService, diagnose_smtp_error, validate_custom_smtp
from services.smtp_transport import SmtpPolicy, SmtpPolicyError, is_public_address, open_smtp


try:
    import truststore
except ImportError:  # Installed on Windows only, where app.py puts it into the ssl module.
    truststore = None


def _openssl_context_class():
    """``ssl.SSLContext`` of the standard library, also when app.py already replaced it."""
    current = ssl.SSLContext
    if truststore is None or current is not truststore.SSLContext:
        return current
    truststore.extract_from_ssl()
    try:
        return ssl.SSLContext
    finally:
        truststore.inject_into_ssl()


OPENSSL_CONTEXT = _openssl_context_class()
TRUST_BACKENDS = {"openssl": OPENSSL_CONTEXT}
if truststore is not None:
    TRUST_BACKENDS["system"] = truststore.SSLContext
# OpenSSL codes, the same in every language: self-signed or unknown issuer, wrong host name.
UNTRUSTED_CODES, HOST_MISMATCH_CODE = {18, 19, 20, 21}, 62


@pytest.fixture(params=sorted(TRUST_BACKENDS))
def trust_backend(request, monkeypatch):
    """Both ways the application verifies servers, whatever other tests imported before."""
    monkeypatch.setattr(ssl, "SSLContext", TRUST_BACKENDS[request.param])
    return request.param


def _certificate(name, issuer=None, issuer_key=None, ca=False):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (
        x509.CertificateBuilder().subject_name(subject).issuer_name(issuer.subject if issuer else subject)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
    )
    if issuer:
        builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        builder = builder.add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False)
    else:
        builder = builder.add_extension(x509.KeyUsage(True, False, False, False, False, True, True, False, False), critical=True)
    return builder.sign(issuer_key or key, hashes.SHA256()), key


class SmtpServer(threading.Thread):
    """Minimal SMTP server on 127.0.0.1 that records what the client sent."""

    def __init__(self, context, *, starttls=True, implicit=False):
        super().__init__(daemon=True)
        self.context, self.starttls, self.implicit = context, starttls, implicit
        self.lines = []
        self.socket = socket.create_server(("127.0.0.1", 0))
        self.port = self.socket.getsockname()[1]
        self.start()

    def run(self):
        while True:
            try:
                connection, _ = self.socket.accept()
            except OSError:
                return
            try:
                connection.settimeout(5)
                self._serve(connection)
            except OSError:
                pass
            finally:
                connection.close()

    def _serve(self, connection):
        encrypted = self.implicit
        if encrypted:
            connection.sendall(connection.recv(1))
            connection = self.context.wrap_socket(connection, server_side=True)
        connection.sendall(b"220 test\r\n")
        while data := connection.recv(4096):
            line = data.decode().strip()
            self.lines.append((encrypted, line))
            command = line.split()[0].upper()
            if command == "EHLO":
                offer = b"250-STARTTLS\r\n" if self.starttls and not encrypted else b""
                connection.sendall(b"250-test\r\n" + offer + b"250 AUTH PLAIN\r\n")
            elif command == "STARTTLS" and self.starttls:
                connection.sendall(b"220 go\r\n")
                connection = self.context.wrap_socket(connection, server_side=True)
                encrypted = True
            elif command == "AUTH":
                connection.sendall(b"235 ok\r\n")
            elif command == "QUIT":
                connection.sendall(b"221 bye\r\n")
                return
            else:
                connection.sendall(b"250 ok\r\n")


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    folder = tmp_path_factory.mktemp("smtp-pki")
    ca, ca_key = _certificate("TEST CA", ca=True)
    (folder / "ca.pem").write_bytes(ca.public_bytes(serialization.Encoding.PEM))

    def server_context(name):
        certificate, key = _certificate(name, ca, ca_key)
        path = folder / f"{name}.pem"
        path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM) + key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        # Not the replaced class: that one verifies the peer, and a client has no certificate.
        context = OPENSSL_CONTEXT(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(path)
        return context

    return {"ca": str(folder / "ca.pem"), "good": server_context("mail.internal.test"),
            "other": server_context("other.internal.test")}


@pytest.fixture()
def implicit_tls(monkeypatch):
    """One plain byte before TLS: antivirus proxies replace the certificate of raw local TLS."""
    connect = socket.create_connection

    def create_connection(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.sendall(b"x")
        connection.recv(1)
        return connection

    return lambda: monkeypatch.setattr(smtp_transport.socket, "create_connection", create_connection)


@pytest.fixture()
def dns(monkeypatch):
    answers = {"mail.internal.test": ["127.0.0.1"], "other.internal.test": ["127.0.0.1"]}
    lookups = []

    def getaddrinfo(host, port, *_args, **_kwargs):
        lookups.append(host)
        result = answers[host]
        addresses = result.pop(0) if result and isinstance(result[0], list) else result
        return [(socket.AF_INET6 if ":" in item else socket.AF_INET, socket.SOCK_STREAM, 6, "", (item, port))
                for item in addresses]

    # create_connection() looks up the literal address; let only that reach the real resolver.
    real = socket.getaddrinfo

    def resolver(host, port, *args, **kwargs):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            return getaddrinfo(host, port)
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(smtp_transport.socket, "getaddrinfo", resolver)
    answers["lookups"] = lookups
    return answers


def _policy(server=None, **values):
    hosts = [f"{name}.internal.test:{server.port}" for name in ("mail", "other")] if server else []
    config = {"SMTP_ALLOWED_HOSTS": hosts, **values}
    return SmtpPolicy.from_config(config)


@pytest.mark.parametrize("implicit", [False, True])
def test_private_ca_works_for_starttls_and_implicit_tls(pki, dns, implicit_tls, trust_backend, implicit):
    server = SmtpServer(pki["good"], implicit=implicit)
    if implicit:
        implicit_tls()
    smtp = open_smtp("mail.internal.test", server.port, use_tls=not implicit, use_ssl=implicit, user="user",
                     password="secret", timeout=5, policy=_policy(server, SMTP_CA_FILE=pki["ca"], ENV="production"))
    smtp.quit()
    assert [encrypted for encrypted, line in server.lines if line.startswith("AUTH")] == [True]
    assert dns["lookups"] == ["mail.internal.test"], "the name is resolved once"


def _connect(server, host, implicit, ca_file):
    return open_smtp(host, server.port, use_tls=not implicit, use_ssl=implicit, user="user", password="secret",
                     timeout=5, policy=_policy(server, SMTP_CA_FILE=ca_file, ENV="production"))


@pytest.mark.parametrize("implicit", [False, True])
@pytest.mark.parametrize("reason", ["unknown_ca", "wrong_name"])
def test_untrusted_certificate_or_wrong_host_name_stops_before_login(
        pki, dns, implicit_tls, trust_backend, implicit, reason):
    """The certificate is for other.internal.test. Changing only the CA or only the name breaks it."""
    server = SmtpServer(pki["other"], implicit=implicit)
    if implicit:
        implicit_tls()
    with contextlib.closing(_connect(server, "other.internal.test", implicit, pki["ca"])):
        assert [line for _, line in server.lines if line.startswith("AUTH")], "control: this pair is accepted"
    server.lines.clear()

    host = "mail.internal.test" if reason == "wrong_name" else "other.internal.test"
    with pytest.raises(ssl.SSLCertVerificationError) as error:
        _connect(server, host, implicit, pki["ca"] if reason == "wrong_name" else "")
    if trust_backend == "openssl":  # Windows gives only a translated text, so there the control decides.
        expected = {HOST_MISMATCH_CODE} if reason == "wrong_name" else UNTRUSTED_CODES
        assert error.value.verify_code in expected
    assert not [line for _, line in server.lines if line.startswith(("AUTH", "MAIL"))]
    assert "certyfikat" in str(diagnose_smtp_error(error.value))


def test_missing_starttls_does_not_fall_back_to_plain_text(pki, dns):
    server = SmtpServer(pki["good"], starttls=False)
    with pytest.raises(smtplib.SMTPNotSupportedError):
        open_smtp("mail.internal.test", server.port, use_tls=True, use_ssl=False, user="user", password="secret",
                  timeout=5, policy=_policy(server, SMTP_CA_FILE=pki["ca"]))
    assert not [line for _, line in server.lines if line.startswith(("AUTH", "MAIL"))]


def test_production_ignores_disabled_verification_and_refuses_plain_login(dns):
    policy = SmtpPolicy.from_config({"ENV": "production", "SMTP_TLS_VERIFY": False, "SMTP_ALLOWED_HOSTS": ["mail.internal.test"]})
    assert policy.tls_context().verify_mode == ssl.CERT_REQUIRED and policy.tls_context().check_hostname
    with pytest.raises(SmtpPolicyError, match="wymaga szyfrowania"):
        open_smtp("mail.internal.test", 25, use_tls=False, use_ssl=False, user="u", password="p", policy=policy)
    assert dns["lookups"] == []


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.5", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1",
    "::1", "::", "fe80::1", "fc00::1", "ff02::1", "::ffff:10.0.0.5", "64:ff9b::7f00:1", "2002:7f00:1::",
])
def test_internal_addresses_are_refused(dns, address):
    assert not is_public_address(ipaddress.ip_address(address))
    dns["evil.example"] = ["8.8.8.8", address]
    for host in ("evil.example", address):
        with pytest.raises(SmtpPolicyError, match="sieci wewnętrznej"):
            open_smtp(host, 25, use_tls=True, use_ssl=False, policy=_policy())


@pytest.mark.parametrize("host", ["2130706433", "0x7f000001", "127.1"])
def test_other_spellings_of_loopback_are_refused(dns, host):
    dns[host] = ["127.0.0.1"]
    with pytest.raises(SmtpPolicyError):
        open_smtp(host, 25, use_tls=True, use_ssl=False, policy=_policy())


def test_dns_rebinding_cannot_change_the_connected_address(dns, monkeypatch):
    dns["rebind.example"] = [["8.8.8.8"], ["127.0.0.1"]]
    connected = []

    def connect(address, _timeout=None, *_args, **_kwargs):
        connected.append(address)
        raise ConnectionRefusedError

    monkeypatch.setattr(smtp_transport.socket, "create_connection", connect)
    with pytest.raises(ConnectionRefusedError):
        open_smtp("rebind.example", 587, use_tls=True, use_ssl=False, policy=_policy())
    assert connected == [("8.8.8.8", 587)]


def test_allowlist_limits_host_and_port():
    policy = SmtpPolicy.from_config({
        "SMTP_ALLOWED_HOSTS": ["Relay.Local:2526", "smtp.example.com", "[fd00::1]:25"],
        "SMTP_HOST": "deploy.local", "SMTP_PORT": 25})
    for host, port in [("relay.local.", 2526), ("smtp.example.com", 465), ("fd00::1", 25), ("deploy.local", 25)]:
        policy.check_target(host, port)
    for host, port in [("relay.local", 25), ("smtp.example.com", 22), ("deploy.local", 6379),
                       ("smtp.example.com.evil.test", 587), ("other.example.com", 587)]:
        with pytest.raises(SmtpPolicyError, match="liście dozwolonych"):
            policy.check_target(host, port)
    with pytest.raises(SmtpPolicyError, match="Niedozwolony port"):
        _policy().check_target("smtp.example.com", 6379)


def test_saving_and_testing_settings_use_the_same_rules(monkeypatch):
    monkeypatch.setattr(smtp_transport, "current_policy", lambda: _policy())
    monkeypatch.setattr("services.mail_settings_service.current_policy", lambda: _policy())
    form = {"form_smtp_mode": "custom", "form_smtp_host": "10.0.0.5", "form_smtp_port": "25",
            "form_smtp_from": "a@example.com"}
    assert "form_smtp_host" in dict(validate_custom_smtp(form))
    with pytest.raises(Exception, match="sieci wewnętrznej"):
        MailSettingsService("secret").test_connection(
            {"smtp_host": "10.0.0.5", "smtp_port": 25, "use_tls": False, "use_ssl": False})
