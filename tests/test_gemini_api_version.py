"""Every Gemini client in this repo is `genai.Client(api_key=...)`, so the API
version it calls is the SDK's default. google-genai 3.x changed that default
from `v1beta` to `v1`, where preview models do not exist: an unpinned deploy
in November 2026 took it and every Vesper turn came back

    404 models/gemini-3-flash-preview is not found for API version v1

while the suite stayed green, because no test builds a real client. This one
does. It makes no call: the client is only built and asked where it would go.
"""
import pytest
from google import genai

from src import gemini_utils


def test_the_sdk_calls_the_api_that_serves_preview_models():
    ids = [gemini_utils.FAST_MODEL, gemini_utils.REASONING_MODEL,
           *gemini_utils.FALLBACK_MODELS]
    if not any("preview" in m or m.endswith("-latest") for m in ids):
        pytest.skip("no preview model in use, so v1 would serve them all")
    client = genai.Client(api_key="not-a-key")
    assert client._api_client._http_options.api_version == "v1beta"
