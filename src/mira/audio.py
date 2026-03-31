from __future__ import annotations

import re
import warnings
from functools import lru_cache
from pathlib import Path

import num2words
import speech_recognition as sr
import torch

from .paths import MODELS_DIR, ensure_runtime_dirs


torch.set_num_threads(4)
DEVICE = torch.device("cpu")
MODEL_PATH = MODELS_DIR / "silero_model.pt"
MODEL_URL = "https://models.silero.ai/models/tts/ru/v4_ru.pt"


@lru_cache(maxsize=1)
def _load_tts_model():
    ensure_runtime_dirs()
    if not MODEL_PATH.exists():
        torch.hub.download_url_to_file(MODEL_URL, str(MODEL_PATH))

    model = torch.package.PackageImporter(str(MODEL_PATH)).load_pickle("tts_models", "model")
    model.to(DEVICE)
    return model


def audio_acting(text: str, name_audio: str) -> str:
    """Convert text to speech with the local Silero model."""

    def replace_number(match: re.Match[str]) -> str:
        return num2words.num2words(int(match.group()), lang="ru")

    def preprocess(raw_text: str) -> str:
        processed = re.sub(r"\d+", replace_number, raw_text)
        stress_dict = {
            "что": "что+",
            "сейчас": "сейча+с",
            "когда": "когда+",
            "потом": "пото+м",
        }
        for word, stressed in stress_dict.items():
            processed = re.sub(fr"\b{word}\b", stressed, processed, flags=re.IGNORECASE)
        return processed

    try:
        output_path = Path(name_audio).with_suffix(".wav")
        processed_text = preprocess(text)
        model = _load_tts_model()

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            audio = model.apply_tts(
                text=processed_text,
                speaker="xenia",
                sample_rate=48000,
            )

        import scipy.io.wavfile as wavfile

        wavfile.write(str(output_path), 48000, audio.numpy())
        return str(output_path)
    except Exception as exc:
        raise ValueError(f"Ошибка при генерации речи: {exc}") from exc


def audio_processing(name_audio: str) -> str:
    recognizer = sr.Recognizer()
    with sr.AudioFile(name_audio) as source:
        user_audio = recognizer.record(source)
    return recognizer.recognize_google(user_audio, language="ru").lower()
