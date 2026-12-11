import httpx
import pytest

from agentic_harness_telegram_connector.speech import SpeechUnavailable, transcribe


async def test_transcribe_posts_the_audio_and_returns_the_text():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"text": " Сделай commit.\n"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        text = await transcribe(http, "http://whisper/v1/", b"ogg-bytes", "voice.ogg")

    assert text == "Сделай commit."
    assert str(requests[0].url) == "http://whisper/v1/audio/transcriptions"
    body = requests[0].read()
    assert b'filename="voice.ogg"' in body and b"ogg-bytes" in body


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, text="oops"),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"error": "FFmpeg conversion failed."}),
    ],
)
async def test_server_failures_are_reported_as_unavailable(response):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: response)) as http:
        with pytest.raises(SpeechUnavailable):
            await transcribe(http, "http://whisper/v1", b"ogg", "voice.ogg")


async def test_unreachable_server_is_reported_as_unavailable():
    def refuse(request):
        raise httpx.ConnectError("All connection attempts failed")

    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as http:
        with pytest.raises(SpeechUnavailable):
            await transcribe(http, "http://whisper/v1", b"ogg", "voice.ogg")
