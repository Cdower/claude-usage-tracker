"""
TLS setup for the hub.

Configured via environment variables (see .env.example):

  TLS_MODE=off          Plain HTTP (default).
  TLS_MODE=self-signed  Generate a private CA plus a server certificate signed
                        by it, stored in TLS_CERT_DIR (default ./certs). The CA
                        is reused across restarts; the server certificate is
                        re-issued when it nears expiry or its hostnames change,
                        checked at startup and every RENEW_CHECK_HOURS while
                        the hub runs. Copy certs/ca.pem to each sync agent.
  TLS_MODE=custom       Serve an externally managed certificate and key from
                        TLS_CERT_FILE and TLS_KEY_FILE (PEM).

  TLS_HOSTNAMES         Extra DNS names / IP addresses the self-signed server
                        certificate should be valid for (comma-separated), e.g.
                        "hub.lan,192.168.1.10". localhost, 127.0.0.1, ::1 and
                        this machine's hostname are always included.

When TLS is enabled the hub listens on HTTPS only.

Run `python hub/hub_tls.py` to generate / refresh the self-signed certificates and
print the CA fingerprint without starting the hub.
"""

import ipaddress
import os
import socket
import ssl
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

MODES = ("off", "self-signed", "custom")

CA_VALID_DAYS = 3650
# Browsers reject leaf certificates valid for more than 398 days.
SERVER_VALID_DAYS = 397
RENEW_BEFORE_DAYS = 30
RENEW_CHECK_HOURS = 12
# Start warning this long before the CA itself expires.
CA_WARN_DAYS = 365


class TLSConfigError(Exception):
    pass


def tls_mode():
    mode = os.environ.get("TLS_MODE", "off").strip().lower() or "off"
    if mode not in MODES:
        raise TLSConfigError(f"TLS_MODE must be one of {', '.join(MODES)} (got '{mode}')")
    return mode


def _default_cert_dir():
    # certs/ lives in the repository root, one level above this package.
    return Path(__file__).parent.parent / "certs"


def _hostnames():
    names = ["localhost", "127.0.0.1", "::1"]
    try:
        host = socket.gethostname()
        if host:
            names.append(host)
    except OSError:
        pass
    extra = os.environ.get("TLS_HOSTNAMES", "")
    names += [n.strip() for n in extra.split(",") if n.strip()]
    # De-duplicate case-insensitively, preserving order.
    seen, out = set(), []
    for n in names:
        if n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out


def _san_entries(names):
    from cryptography import x509

    entries = []
    for n in names:
        try:
            entries.append(x509.IPAddress(ipaddress.ip_address(n)))
        except ValueError:
            entries.append(x509.DNSName(n.lower()))
    return entries


def _write_atomic(path, data, mode):
    """
    Replace path with data atomically: readers see the old file or the new one,
    never a partial write. The temp file is created 0600 (mkstemp), so a private
    key is never readable by others, even briefly.
    """
    fd, tmp = tempfile.mkstemp(dir=Path(path).parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _write_key(path, key):
    _write_atomic(path, _key_pem(key), 0o600)


def _write_cert(path, cert):
    from cryptography.hazmat.primitives import serialization

    _write_atomic(path, cert.public_bytes(serialization.Encoding.PEM), 0o644)


def _public_der(key):
    """Public key as DER bytes, for comparing a private key with a certificate."""
    from cryptography.hazmat.primitives import serialization

    return key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def _new_key():
    from cryptography.hazmat.primitives.asymmetric import ec

    return ec.generate_private_key(ec.SECP256R1())


def _key_pem(key):
    from cryptography.hazmat.primitives import serialization

    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _load_key(path):
    from cryptography.hazmat.primitives import serialization

    return serialization.load_pem_private_key(Path(path).read_bytes(), password=None)


def _load_cert(path):
    from cryptography import x509

    return x509.load_pem_x509_certificate(Path(path).read_bytes())


def _create_ca(ca_cert_path, ca_key_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.x509.oid import NameOID

    key = _new_key()
    name = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Claude Usage Tracker"),
            x509.NameAttribute(
                NameOID.COMMON_NAME, f"Claude Usage Tracker Local CA ({socket.gethostname()})"
            ),
        ]
    )
    now = datetime.now(timezone.utc)
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=CA_VALID_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(ski, critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    _write_key(ca_key_path, key)
    _write_cert(ca_cert_path, cert)
    return cert, key


def _create_server_cert(cert_path, key_path, ca_cert, ca_key, names):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    key = _new_key()
    now = datetime.now(timezone.utc)
    ca_ski = ca_cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0])]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        # Never outlive the CA: a certificate is only trusted while its issuer is.
        .not_valid_after(min(now + timedelta(days=SERVER_VALID_DAYS), ca_cert.not_valid_after_utc))
        .add_extension(x509.SubjectAlternativeName(_san_entries(names)), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    # Each file is replaced atomically. If the process stops between the two,
    # _server_cert_needs_renewal sees the key/cert mismatch and re-issues.
    _write_key(key_path, key)
    _write_cert(cert_path, cert)


def _server_cert_needs_renewal(cert_path, key_path, ca_cert, names):
    from cryptography import x509

    if not (Path(cert_path).exists() and Path(key_path).exists()):
        return "missing"
    try:
        cert = _load_cert(cert_path)
        key = _load_key(key_path)
    except Exception:
        return "unreadable"
    if _public_der(key.public_key()) != _public_der(cert.public_key()):
        return "key does not match certificate"
    try:
        # Raises if the issuer name doesn't match the CA or the signature is bad.
        cert.verify_directly_issued_by(ca_cert)
    except Exception:
        return "not signed by the current CA"
    if cert.not_valid_after_utc - datetime.now(timezone.utc) < timedelta(days=RENEW_BEFORE_DAYS):
        return "expiring"
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return "no subjectAltName"
    if set(san) != set(_san_entries(names)):
        return "hostnames changed"
    return None


def ensure_self_signed(cert_dir=None, log=print):
    """
    Create the private CA (once) and a current server certificate.
    Returns (server_cert_path, server_key_path, ca_cert_path).
    """
    cert_dir = Path(cert_dir or os.environ.get("TLS_CERT_DIR") or _default_cert_dir())
    cert_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(cert_dir, 0o700)

    ca_cert_path = cert_dir / "ca.pem"
    ca_key_path = cert_dir / "ca-key.pem"
    cert_path = cert_dir / "server.pem"
    key_path = cert_dir / "server-key.pem"

    have_cert, have_key = ca_cert_path.exists(), ca_key_path.exists()
    if have_cert and have_key:
        ca_cert, ca_key = _load_cert(ca_cert_path), _load_key(ca_key_path)
        if _public_der(ca_key.public_key()) != _public_der(ca_cert.public_key()):
            raise TLSConfigError(
                f"{ca_key_path} does not match {ca_cert_path}; restore the matching "
                f"pair, or delete both to create a new CA (then copy the new ca.pem "
                f"to every sync agent)"
            )
    elif have_cert or have_key:
        # Never silently replace a CA that agents already trust.
        present, missing = (ca_cert_path, ca_key_path) if have_cert else (ca_key_path, ca_cert_path)
        raise TLSConfigError(
            f"found {present} but not {missing}; restore the missing file, or delete "
            f"{present} to create a new CA (then copy the new ca.pem to every sync agent)"
        )
    else:
        log(f"TLS: creating private CA in {cert_dir}")
        ca_cert, ca_key = _create_ca(ca_cert_path, ca_key_path)

    ca_left = ca_cert.not_valid_after_utc - datetime.now(timezone.utc)
    ca_expiry = ca_cert.not_valid_after_utc.date().isoformat()
    if ca_left < timedelta(days=RENEW_BEFORE_DAYS):
        raise TLSConfigError(
            f"CA certificate {ca_cert_path} expires {ca_expiry}; delete {ca_cert_path} "
            f"and {ca_key_path} to create a new CA, then copy the new ca.pem to every "
            f"sync agent"
        )
    if ca_left < timedelta(days=CA_WARN_DAYS):
        log(
            f"TLS: WARNING: CA certificate expires {ca_expiry}. Before then, delete "
            f"{ca_cert_path} and {ca_key_path}, restart, and copy the new ca.pem to "
            f"every sync agent"
        )

    names = _hostnames()
    reason = _server_cert_needs_renewal(cert_path, key_path, ca_cert, names)
    if reason:
        log(f"TLS: issuing server certificate ({reason}) for: {', '.join(names)}")
        _create_server_cert(cert_path, key_path, ca_cert, ca_key, names)

    return str(cert_path), str(key_path), str(ca_cert_path)


def ca_fingerprint(ca_cert_path):
    from cryptography.hazmat.primitives import hashes

    return _load_cert(ca_cert_path).fingerprint(hashes.SHA256()).hex(":").upper()


def _server_context(cert_file, key_file):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        ctx.load_cert_chain(cert_file, key_file)
    except (OSError, ssl.SSLError) as e:
        raise TLSConfigError(f"could not load certificate/key ({cert_file}, {key_file}): {e}")
    return ctx


class _RenewingContext:
    """
    Serves the self-signed certificate and picks up renewals without a restart.

    The server socket is wrapped once with `base`. Its SNI callback, which
    OpenSSL runs for every handshake (with or without SNI), switches each new
    connection to `current`. Renewal builds a fresh context and swaps the
    reference, so no context is modified while connections are using it.
    """

    def __init__(self, cert_file, key_file, log):
        self.log = log
        self.base = _server_context(cert_file, key_file)
        self.current = self.base
        self.base.sni_callback = self._select

    def _select(self, ssl_obj, server_name, base):
        ssl_obj.context = self.current

    def _check(self):
        try:
            cert_file, key_file, _ = ensure_self_signed(log=self.log)
            self.current = _server_context(cert_file, key_file)
        except Exception as e:
            self.log(
                f"TLS: certificate renewal check failed, still serving the current certificate: {e}"
            )

    def start(self, interval_seconds):
        def run():
            while True:
                time.sleep(interval_seconds)
                self._check()

        threading.Thread(target=run, name="tls-renewal", daemon=True).start()


def server_ssl_context(auto_renew=True, log=print):
    """
    Return an ssl.SSLContext for the configured TLS_MODE, or None for plain HTTP.
    Raises TLSConfigError on misconfiguration so the hub never silently falls
    back to HTTP when TLS was requested.

    In self-signed mode with auto_renew, a background thread re-checks the
    server certificate every RENEW_CHECK_HOURS and serves a renewed one to new
    connections without a restart.
    """
    mode = tls_mode()
    if mode == "off":
        return None

    if mode == "custom":
        cert_file = os.environ.get("TLS_CERT_FILE", "").strip()
        key_file = os.environ.get("TLS_KEY_FILE", "").strip()
        if not cert_file or not key_file:
            raise TLSConfigError("TLS_MODE=custom requires TLS_CERT_FILE and TLS_KEY_FILE")
        log(f"TLS: serving certificate {cert_file}")
        return _server_context(cert_file, key_file)

    cert_file, key_file, ca_file = ensure_self_signed(log=log)
    log(f"TLS: CA certificate for sync agents: {ca_file}")
    log(f"TLS: CA SHA-256 fingerprint: {ca_fingerprint(ca_file)}")
    if not auto_renew:
        return _server_context(cert_file, key_file)
    renewing = _RenewingContext(cert_file, key_file, log)
    renewing.start(RENEW_CHECK_HOURS * 3600)
    return renewing.base


if __name__ == "__main__":
    cert, key, ca = ensure_self_signed()
    print(f"Server certificate: {cert}")
    print(f"Server key:         {key}")
    print(f"CA certificate:     {ca}")
    print(f"CA SHA-256:         {ca_fingerprint(ca)}")
