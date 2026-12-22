"""The Komodor custom events endpoint. Opt-in; see docs/live-tests.md.

Komodor's documentation gives the request body but not the URL, so this checks the one
your account uses. It proves the endpoint takes the event and refuses a wrong key. Only
a person looking at Komodor can say the event is shown where they expect it.
"""

from __future__ import annotations

import os

import pytest

from tests.live.gate import settings, skip_reason
from tremor.platforms import komodor_request, send, validate_platform_url
from tremor.runner import RunResult, run_experiment
from tremor.schema import Experiment

SKIP = skip_reason(os.environ, "komodor")
pytestmark = [pytest.mark.live_komodor, pytest.mark.skipif(SKIP is not None, reason=SKIP or "")]


@pytest.fixture(scope="module")
def values() -> dict[str, str]:
    found = settings(os.environ, "komodor")
    validate_platform_url(found["TREMOR_LIVE_KOMODOR_URL"])
    return found


@pytest.fixture(scope="module")
def result() -> RunResult:
    """A run that touched nothing: one second of watching, with no probes."""
    experiment = Experiment.model_validate(
        {
            "apiVersion": "tremor/v1alpha1",
            "kind": "Experiment",
            "metadata": {"name": "tremor-live-check"},
            "hypothesis": "This event is a test of the Komodor integration.",
            "fault": {"type": "pod-delete"},
            "blastRadius": {"namespace": "tremor-live-check", "labelSelector": "app=live"},
            "duration": "1s",
        }
    )
    return run_experiment(experiment, None, observe=True)


def test_an_event_is_accepted(values: dict[str, str], result: RunResult) -> None:
    url, key = values["TREMOR_LIVE_KOMODOR_URL"], values["TREMOR_KOMODOR_API_KEY"]

    delivery = send(komodor_request(result, url, key))

    assert delivery.delivered, f"Komodor answered {delivery.http_status}"


def test_a_wrong_key_is_refused(values: dict[str, str], result: RunResult) -> None:
    """Without this, any URL that answers 200 to everything would look right."""
    url = values["TREMOR_LIVE_KOMODOR_URL"]

    delivery = send(komodor_request(result, url, "not-a-real-key"))

    assert not delivery.delivered
    assert delivery.http_status in {401, 403}
