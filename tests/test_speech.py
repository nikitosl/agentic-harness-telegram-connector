import httpx

from agentic_harness_telegram_connector.speech import transcribe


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
