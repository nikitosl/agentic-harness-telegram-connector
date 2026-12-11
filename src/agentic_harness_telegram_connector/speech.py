async def transcribe(http, base_url, data, filename):
    """Text of a voice message from an OpenAI-compatible speech-to-text server, such as whisper.cpp."""
    response = await http.post(
        base_url.rstrip("/") + "/audio/transcriptions", files={"file": (filename, data)}, data={"model": "whisper-1"}
    )
    response.raise_for_status()
    return response.json()["text"].strip()
