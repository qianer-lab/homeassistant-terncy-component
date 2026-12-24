"""Explicit public-leaf inspection only; never an authenticated MQTT connection."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import ipaddress
import re
import ssl
from dataclasses import dataclass

from cryptography import x509

INSPECT_TIMEOUT = 8


@dataclass(frozen=True)
class PublicLeaf:
    fingerprint: str
    subject: str
    issuer: str
    not_before: str
    not_after: str
    dns_names: str


def configured_route(data):
    """Use only the saved gateway address and SNI identity; no discovery scan."""
    hub, port = data.get("identifier"), data.get("port")
    if not isinstance(hub, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,63}", hub):
        raise ValueError("invalid saved gateway identity")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid saved gateway port")
    address = ipaddress.ip_address(data.get("host", ""))
    if address.is_unspecified or address.is_multicast:
        raise ValueError("invalid saved gateway address")
    return hub, str(address), port


def _display(value):
    # Untrusted certificate text is data, not markup or an assertion of identity.
    return "".join(c if c.isprintable() and c not in "[]<>*_`" else " " for c in str(value))[:512] or "—"


async def inspect_public_leaf(route):
    """One bounded TLS handshake, no HTTP, MQTT, token or client certificate.

    This inspection intentionally accepts an unverified public certificate to
    display its fingerprint. It conveys no trust and is never used by the
    authenticated channel. Only explicit verified consent can save a pin.
    """
    hub, address, port = route
    # Revalidate the tuple even when called separately.
    configured_route({"identifier":hub, "host":address, "port":port})
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    writer = None
    try:
        async with asyncio.timeout(INSPECT_TIMEOUT):
            _, writer = await asyncio.open_connection(
                address, port, ssl=context, server_hostname=hub + ".local",
                ssl_handshake_timeout=INSPECT_TIMEOUT,
            )
            tls = writer.get_extra_info("ssl_object")
            der = tls.getpeercert(binary_form=True) if tls else None
            if not der:
                raise ValueError("no public leaf")
            cert = x509.load_der_x509_certificate(der)
            now = datetime.now(timezone.utc)
            if not cert.not_valid_before_utc <= now <= cert.not_valid_after_utc:
                raise ValueError("certificate validity")
            try:
                names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
            except x509.ExtensionNotFound:
                names = []
            return PublicLeaf(
                hashlib.sha256(der).hexdigest(),
                _display(cert.subject.rfc4514_string()),
                _display(cert.issuer.rfc4514_string()),
                cert.not_valid_before_utc.isoformat(), cert.not_valid_after_utc.isoformat(),
                _display(", ".join(names)),
            )
    finally:
        if writer:
            writer.close()
            try:
                async with asyncio.timeout(1):
                    await writer.wait_closed()
            except (TimeoutError, OSError, ssl.SSLError):
                pass
