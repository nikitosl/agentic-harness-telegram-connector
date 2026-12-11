import httpx


class SpeechUnavailable(Exception):
    """The speech-to-text server could not be reached or gave no text."""


async def transcribe(http, base_url, data, filename):
    """Text of a voice message from an OpenAI-compatible speech-to-text server, such as whisper.cpp."""
    try:
        response = await http.post(
            base_url.rstrip("/") + "/audio/transcriptions", files={"file": (filename, data)}, data={"model": "whisper-1"}
        )
        response.raise_for_status()
        return response.json()["text"].strip()
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SpeechUnavailable(str(exc)) from exc
