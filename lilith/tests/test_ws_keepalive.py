"""Гварды 0.7.3 (ADR-033): WS keepalive из конфига + grace при падении TTS.

Поле 06.12: генерация дольше ~20 с рвала WS-сессию по keepalive ping timeout,
колпак ``chat max_tokens: 300`` был временным лекарством. Здесь проверяются оба
лечения: настраиваемый keepalive и деградация в text-only без потери сессии.

Все тесты герметичны: ни GPU, ни сети, ни моделей.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from lilith_core.app import create_app
from lilith_core.config import ServerSettings
from lilith_core.run import uvicorn_kwargs
from lilith_core.voice import VoiceProfile, write_wav

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RATE = 24000


def one_chunk() -> bytes:
    return write_wav(b"\x00\x00" * 400, RATE)


class _BrokenBackend:
    """Фейковое горло: отдаёт один кусок и падает (поле: TTS умер в середине)."""

    name = "broken"

    def __init__(self, *, chunk: bool = True) -> None:
        self.with_chunk = chunk
        self.calls = 0
        self.seen: list[str] = []

    async def synthesize(self, text: str, profile) -> bytes:
        raise RuntimeError("tts-down")

    def loaded(self) -> bool:
        return False

    def unload(self) -> None:
        return None

    async def stream(self, text: str, profile):
        self.calls += 1
        self.seen.append(text)
        if self.with_chunk:
            yield one_chunk()
        raise RuntimeError("tts-down-mid-utterance")


class _FakeTTS:
    """Мини-реестр горла: один сломанный движок, фолбэка нет."""

    def __init__(self, backend: _BrokenBackend) -> None:
        self.backend = backend
        self._backends = {backend.name: backend}
        self.profiles: dict = {}
        self.default_profile = "test"

    def profile(self, name):
        return VoiceProfile(name=name or "test", backend="fake")

    def pick_backend(self, profile):
        return self.backend

    def pick_fallback(self, profile, exclude=None):
        return None

    def describe(self):
        return []

    def backend_names(self):
        return [self.backend.name]


@pytest.fixture
def voice_app(settings, tmp_project: Path):
    """Приложение с включённым голосом и локальным манифестом паков."""
    settings.features.voice_enabled = True
    settings.voice.packs_manifest = str(tmp_project / "models" / "packs.yaml")
    settings.voice.packs_root = str(tmp_project)
    (tmp_project / "models").mkdir(exist_ok=True)
    (tmp_project / "models" / "packs.yaml").write_text("packs: {}\n", encoding="utf-8")
    return create_app(settings)


def make_client(app) -> TestClient:
    return TestClient(app)


def collect_until_done(ws, limit: int = 300) -> list[dict]:
    """Собрать кадры FACE до ``done`` (страховка от вечного ожидания)."""
    frames: list[dict] = []
    for _ in range(limit):
        message = ws.receive_json()
        frames.append(message)
        data = message.get("data") or {}
        if message.get("type") == "face" and data.get("kind") == "done":
            return frames
    raise AssertionError("кадр done не пришёл — сессия повисла")


# --------------------------------------------------------------------------- #
# 1. Keepalive из конфига                                                       #
# --------------------------------------------------------------------------- #
class TestKeepaliveConfig:
    def test_defaults_are_20_120(self) -> None:
        server = ServerSettings()
        assert server.ws_ping_interval == 20.0
        assert server.ws_ping_timeout == 120.0

    @pytest.mark.parametrize("name", ["config.yaml", "local.yaml"])
    def test_yaml_has_keys(self, name: str) -> None:
        data = yaml.safe_load((PROJECT_ROOT / "config" / name).read_text(encoding="utf-8"))
        server = data["server"]
        assert server["ws_ping_interval"] == 20.0
        assert server["ws_ping_timeout"] == 120.0

    def test_uvicorn_gets_keepalive_from_settings(self, settings) -> None:
        settings.server.ws_ping_interval = 7.5
        settings.server.ws_ping_timeout = 300.0
        kwargs = uvicorn_kwargs(settings, host="127.0.0.1", port=8765)
        assert kwargs["ws_ping_interval"] == 7.5
        assert kwargs["ws_ping_timeout"] == 300.0
        assert kwargs["ws_max_size"] == settings.server.ws_max_message_size


# --------------------------------------------------------------------------- #
# 2. Grace: TTS упал — текст доехал, сессия жива, done(tts_down)                #
# --------------------------------------------------------------------------- #
class TestTtsGrace:
    def test_failure_after_first_chunk_keeps_session_alive(self, voice_app) -> None:
        app = voice_app
        app.state.voice.tts = _FakeTTS(_BrokenBackend(chunk=True))
        with make_client(app) as client:
            with client.websocket_connect("/ws") as ws:
                ws.receive_json()  # hello
                ws.receive_json()  # system

                # текст уже в панели (эхо-режим), озвучка падает после первого куска
                ws.send_json({"type": "chat", "text": "Привет, Кирюша!"})
                chat = ws.receive_json()
                assert chat["type"] == "chat" and chat["text"] == "Привет, Кирюша!"

                ws.send_json({"type": "voice", "text": "Привет, Кирюша!"})
                frames = collect_until_done(ws)

                done = frames[-1]["data"]
                assert done["kind"] == "done"
                assert done["reason"] == "tts_down"
                audio = [f for f in frames if (f.get("data") or {}).get("kind") == "audio"]
                assert audio, "уже сгенерированный кусок должен дойти до панели"

                # сессия жива: следующий кадр обслуживается
                ws.send_json({"type": "hello", "data": {"client_id": "after-tts-down"}})
                reply = ws.receive_json()
                assert reply["type"] == "system"
                assert reply["data"]["client_id"] == "after-tts-down"

    def test_failure_before_first_chunk_still_closes_with_done(self, voice_app) -> None:
        app = voice_app
        app.state.voice.tts = _FakeTTS(_BrokenBackend(chunk=False))
        with make_client(app) as client:
            with client.websocket_connect("/ws") as ws:
                ws.receive_json()
                ws.receive_json()
                ws.send_json({"type": "voice", "text": "тишина"})
                frames = collect_until_done(ws)
                assert frames[-1]["data"]["reason"] == "tts_down"
                assert not [f for f in frames if (f.get("data") or {}).get("kind") == "audio"]

    def test_speech_extraction_still_works_with_grace(self, voice_app) -> None:
        """Регрессия: grace не отменяет speech-extraction — тег не доходит до TTS."""
        app = voice_app
        backend = _BrokenBackend(chunk=False)
        app.state.voice.tts = _FakeTTS(backend)
        with make_client(app) as client:
            with client.websocket_connect("/ws") as ws:
                ws.receive_json()
                ws.receive_json()
                ws.send_json({"type": "voice", "text": "[emotion: joy] Привет, Кирюша"})
                collect_until_done(ws)
                assert backend.seen, "TTS не вызван"
                sent = backend.seen[0]
                assert "emotion" not in sent          # каркас вырезан
                assert sent.startswith("Привет, Кирю")
                assert "\u0301" in sent               # препроцессинг ударений жив

    def test_empty_speech_does_not_call_tts_and_keeps_session(self, voice_app) -> None:
        """Только каркас: озвучивать нечего, функция выходит до TTS — сессия жива."""
        app = voice_app
        backend = _BrokenBackend(chunk=False)
        app.state.voice.tts = _FakeTTS(backend)
        with make_client(app) as client:
            with client.websocket_connect("/ws") as ws:
                ws.receive_json()
                ws.receive_json()
                ws.send_json({"type": "voice", "text": "[emotion: joy]"})
                ws.send_json({"type": "hello", "data": {"client_id": "alive"}})
                reply = ws.receive_json()
                assert reply["type"] == "system"
                assert backend.calls == 0
