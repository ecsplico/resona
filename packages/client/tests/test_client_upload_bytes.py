"""upload_bytes / submit_upload: in-memory uploads and jobs for an existing upload."""
import json
from unittest.mock import call, patch

import httpx
import pytest
import respx

from resona_client.client import JobRef, PolicyDeniedError, ResonaAPIError, ResonaClient, Upload

BASE = "http://localhost:7000"
WAV_HEAD = b"RIFF\x24\x00\x00\x00WAVEfmt "
STORED = httpx.Response(201, json={"upload_id": "upl_1", "sha256": "ab", "size": 12})


def busy(retry_after: str | None = "5") -> httpx.Response:
    return httpx.Response(503, json={"error": "hub_busy", "message": "try again"},
                          headers={} if retry_after is None else {"Retry-After": retry_after})


@respx.mock
def test_upload_bytes_sends_content_as_multipart_file():
    route = respx.post(f"{BASE}/v1/uploads").mock(
        return_value=httpx.Response(201, json={"upload_id": "upl_1", "sha256": "ab", "size": 12})
    )
    up = ResonaClient(base_url=BASE, api_key="k").upload_bytes("clip.wav", WAV_HEAD)

    assert up == Upload(upload_id="upl_1", sha256="ab", size=12)
    request = route.calls.last.request
    assert request.headers["Authorization"] == "Bearer k"
    assert b'name="file"' in request.content
    assert b"Content-Type: audio/x-wav" in request.content or b"Content-Type: audio/wav" in request.content
    assert WAV_HEAD in request.content


@respx.mock
def test_upload_retries_a_busy_hub_with_the_whole_file(tmp_path):
    path = tmp_path / "clip.wav"
    path.write_bytes(WAV_HEAD)
    route = respx.post(f"{BASE}/v1/uploads").mock(side_effect=[busy("5"), busy("3600"), STORED])
    with patch("resona_client.client.time.sleep") as sleep:
        up = ResonaClient(base_url=BASE, api_key="k").upload(path)

    assert up.upload_id == "upl_1"
    assert sleep.call_args_list == [call(5.0), call(10.0)]  # Retry-After, capped
    assert [WAV_HEAD in sent.request.content for sent in route.calls] == [True] * 3


@respx.mock
def test_upload_bytes_gives_up_after_three_busy_answers():
    route = respx.post(f"{BASE}/v1/uploads").mock(side_effect=[busy(None), busy("soon"), busy()])
    with patch("resona_client.client.time.sleep") as sleep:
        with pytest.raises(ResonaAPIError) as error:
            ResonaClient(base_url=BASE, api_key="k").upload_bytes("clip.wav", WAV_HEAD)

    assert (error.value.status, error.value.code) == (503, "hub_busy")
    assert route.call_count == 3
    assert sleep.call_args_list == [call(1.0), call(2.0)]  # no usable Retry-After: as for POST /v1/jobs


@pytest.mark.parametrize("failure", [
    httpx.Response(503, json={"error": "unavailable", "message": "proxy"}),
    httpx.Response(503, text="<html>bad gateway</html>"),
    httpx.Response(504, json={"error": "timeout", "message": "proxy"}),
    httpx.Response(413, json={"error": "too_large", "message": "too large"}),
    httpx.ConnectError("connection reset"),
])
@respx.mock
def test_upload_retries_nothing_but_a_busy_hub(failure):
    """The file may be stored already, and an upload has no idempotency key."""
    route = respx.post(f"{BASE}/v1/uploads").mock(side_effect=[failure, STORED])
    with patch("resona_client.client.time.sleep") as sleep:
        with pytest.raises((ResonaAPIError, httpx.ConnectError)):
            ResonaClient(base_url=BASE, api_key="k").upload_bytes("clip.wav", WAV_HEAD)
    assert route.call_count == 1 and not sleep.called


@respx.mock
def test_submit_upload_posts_job_without_uploading_again():
    uploads = respx.post(f"{BASE}/v1/uploads")
    jobs = respx.post(f"{BASE}/v1/jobs").mock(
        return_value=httpx.Response(202, json={"job_id": 9, "status": "pending"})
    )
    ref = ResonaClient(base_url=BASE, api_key="k").submit_upload(
        "upl_1", kind="document", execution_profile="cpu-private",
        options={"ocr": "auto"}, idempotency_key="key-1",
    )

    assert ref == JobRef(job_id=9, status="pending")
    assert not uploads.called
    request = jobs.calls.last.request
    assert request.headers["Idempotency-Key"] == "key-1"
    assert json.loads(request.content) == {
        "kind": "document", "upload_id": "upl_1", "private": True,
        "execution_profile": "cpu-private", "options": {"ocr": "auto"},
    }


@respx.mock
def test_submit_upload_rejects_options_of_other_kind_before_any_request():
    jobs = respx.post(f"{BASE}/v1/jobs")
    with pytest.raises(ValueError):
        ResonaClient(base_url=BASE).submit_upload("upl_1", kind="audio", options={"ocr": "auto"})
    assert not jobs.called


@respx.mock
def test_submit_upload_reuses_key_on_retry_and_surfaces_policy_denial():
    jobs = respx.post(f"{BASE}/v1/jobs").mock(side_effect=[
        httpx.Response(503, json={"error": "unavailable", "message": "busy"}),
        httpx.Response(403, json={"error": "policy_denied", "message": "cloud disabled"}),
    ])
    with pytest.raises(PolicyDeniedError):
        ResonaClient(base_url=BASE).submit_upload("upl_1", kind="audio", private=False)
    keys = {call.request.headers["Idempotency-Key"] for call in jobs.calls}
    assert len(jobs.calls) == 2 and len(keys) == 1
