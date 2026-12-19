"""Device certificate (adapted from Keystone's tls.py, Apache-2.0) and controller pinning."""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import ipaddress
import logging
import os
import ssl
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

LOG = logging.getLogger(__name__)


def ensure_certificate(state_dir: Path, mac: str, ip: str) -> tuple[Path, Path]:
    """Self-signed RSA-2048 cert with CN=MAC, used both for the 443 server and as the WSS client cert.

    A real G6 Entry serves a shared `CN=camera.ubnt.dev` cert on 443; Protect doesn't verify it.
    Keystone's CN=MAC client cert is what Protect is known to accept on 7442.
    """
    cert_path, key_path = state_dir / "device.crt", state_dir / "device.key"
    if cert_path.is_file() and key_path.is_file():
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        if cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == mac.upper():
            return cert_path, key_path
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, mac.upper())])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(ip))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                   serialization.NoEncryption()))
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    LOG.info("Generated device certificate for %s", mac)
    return cert_path, key_path


def server_context(cert: Path, key: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx


def client_context(cert: Path, key: Path) -> ssl.SSLContext:
    """Presents the device cert; the controller is authenticated by a SHA-256 pin instead of a CA."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.load_cert_chain(cert, key)
    return ctx


async def peer_fingerprint(host: str, port: int, ctx: ssl.SSLContext) -> bytes:
    """SHA-256 of the peer's leaf certificate (for trust-on-first-use pinning)."""
    _, writer = await asyncio.wait_for(asyncio.open_connection(host, port, ssl=ctx), 10)
    try:
        der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    finally:
        writer.close()
    return hashlib.sha256(der).digest()
