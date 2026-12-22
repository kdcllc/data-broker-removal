"""Host rules shared by the inbox and confirmation links."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

# A plain ASCII hostname. Anything else (backslashes, spaces, control characters,
# percent-escapes) is rejected, because browsers and urlsplit can disagree on the host.
HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*$")


def _unsafe_chars(url: str) -> bool:
    return any(c == "\\" or c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)


def host_allowed(url: str, domain: str) -> bool:
    """True when ``url`` is https on ``domain`` or one of its subdomains."""
    if _unsafe_chars(url):
        return False
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        _ = parts.port  # raises ValueError on a malformed port
    except ValueError:
        return False
    if not HOST_RE.match(host):
        return False
    d = domain.lower().strip().rstrip(".")
    if parts.scheme != "https" or not host or not d or parts.username or parts.password:
        return False
    return host == d or host.endswith("." + d)
