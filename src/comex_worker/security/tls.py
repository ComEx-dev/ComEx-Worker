from __future__ import annotations

import os
import ssl
from pathlib import Path

from comex_worker.core.errors import TlsError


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
    client_cert: Path | None = None,
    client_key: Path | None = None,
) -> ssl.SSLContext:
    """Build a verifying client TLS context.

    Verification is never disabled. Corporate CA bundles add trust on top of the
    platform trust store; the OS store remains active for Windows and Linux.
    """
    context = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    bundle = resolve_ca_bundle(ca_bundle)
    if bundle is not None:
        if not bundle.is_file():
            raise TlsError(
                "Configured CA bundle is missing or not a file. Provide an approved corporate CA bundle."
            )
        try:
            context.load_verify_locations(cafile=str(bundle))
        except (ssl.SSLError, OSError) as exc:
            raise TlsError("Failed to load the configured CA bundle") from exc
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
