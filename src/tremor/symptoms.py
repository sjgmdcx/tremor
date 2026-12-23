"""Symptom tags: what a run observed, never why.

Tags come from a fixed enum so downstream tools can rely on them. Each one names
something Tremor measured. A tag such as "503 cascade" would claim a cause Tremor
cannot see, so none exists.
"""

from __future__ import annotations

from enum import Enum


class Symptom(str, Enum):
    NOT_STEADY = "not_steady"
    PROBE_HTTP_STATUS = "probe_http_status"
    PROBE_TIMEOUT = "probe_timeout"
    PROBE_CONNECTION_ERROR = "probe_connection_error"
    PROBE_INVALID_RESULT = "probe_invalid_result"
    PROMETHEUS_THRESHOLD = "prometheus_threshold"
    KUBERNETES_THRESHOLD = "kubernetes_threshold"
    ABORT_TRIPPED = "abort_tripped"
    RESTORE_SLOW = "restore_slow"
    RESTORE_FAILED = "restore_failed"
    SINGLE_REPLICA = "single_replica"


#: A restore that took at least this share of ``restore.timeoutSeconds`` is "slow".
#: This is a guess until there is real run history to calibrate against.
RESTORE_SLOW_FRACTION = 0.5
