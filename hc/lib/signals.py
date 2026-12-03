from __future__ import annotations

import re

# systemd exposes signal names without the "SIG" prefix in $EXIT_STATUS
# (for example "TERM", "KILL", "SEGV"). Accept both the short and the
# canonical form so the ping URL works with either style.
_SIGNAL_NAME_RE = re.compile(r"^[A-Z][A-Z0-9+_.-]*$")
_SIGNAL_NAME_MAX_LEN = 16


def normalize_signal_name(value: str) -> str | None:
    """Return the canonical, uppercase signal name (for example SIGTERM).

    Return None if *value* does not look like a systemd signal name. This
    deliberately does not restrict the input to signals known to the local
    platform: a process can be killed by platform-specific or realtime
    signals, and those still mean the process did not exit cleanly.
    """

    text = value.strip()
    if not text:
        return None

    name = text.upper()
    if name.startswith("SIG"):
        name = name[3:]
        if not name:
            return None

    if not _SIGNAL_NAME_RE.match(name):
        return None

    canonical = "SIG" + name
    if len(canonical) > _SIGNAL_NAME_MAX_LEN:
        return None

    return canonical
