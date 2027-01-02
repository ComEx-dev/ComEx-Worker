from __future__ import annotations

import os
import ssl
from importlib import resources
from pathlib import Path

from comex_worker.core.errors import TlsError

_ZSCALER_ROOT_CA_RESOURCE = "zscaler_root_ca.pem"


def resolve_ca_bundle(ca_bundle: Path | None) -> Path | None:
    if ca_bundle is not None:
        return ca_bundle
    env_bundle = os.environ.get("SSL_CERT_FILE")
    if env_bundle:
        return Path(env_bundle)
    return None


def build_ssl_context(
    ca_bundle: Path | None,
    *,
    allow_cert: bool = False,
    client_cert: Path | None = None,
    client_key: Path | None = None,
) -> ssl.SSLContext:
    """Build a verifying client TLS context.

    Verification is never disabled. An explicit conductor.ca_bundle or
    SSL_CERT_FILE replaces the platform trust store with only the approved roots,
    so roots present only in the OS store cannot break or widen HTTP trust.
    When neither is set, allow_cert trusts only the embedded renewed Zscaler root CA.
    When neither trust anchor is configured, the platform trust store is used.
    """
    bundle = resolve_ca_bundle(ca_bundle)
    context = (
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        if bundle is not None or allow_cert
        else ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH)
    )
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    if bundle is not None:
        if not bundle.is_file():
            raise TlsError(
                "Configured CA bundle is missing or not a file. Provide an approved corporate CA bundle."
            )
        try:
            context.load_verify_locations(cafile=str(bundle))
        except (ssl.SSLError, OSError) as exc:
            raise TlsError("Failed to load the configured CA bundle") from exc
    elif allow_cert:
        try:
            pem = (
                resources.files("comex_worker.security")
                .joinpath(_ZSCALER_ROOT_CA_RESOURCE)
                .read_text(encoding="ascii")
            )
        except OSError as exc:
            raise TlsError("Embedded renewed Zscaler root CA resource is unavailable") from exc
        try:
            context.load_verify_locations(cadata=pem)
        except ssl.SSLError as exc:
            raise TlsError("Failed to load the embedded renewed Zscaler root CA") from exc
    if (client_cert is None) != (client_key is None):
        raise TlsError("Both client_cert and client_key must be configured together")
    if client_cert is not None and client_key is not None:
        if not client_cert.is_file() or not client_key.is_file():
            raise TlsError("Configured client certificate or key file is missing")
        try:
            context.load_cert_chain(certfile=str(client_cert), keyfile=str(client_key))
        except (ssl.SSLError, OSError) as exc:
            raise TlsError("Failed to load the configured client certificate") from exc
    return context
