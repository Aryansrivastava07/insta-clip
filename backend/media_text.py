"""CPU fallback for media that could not be transcribed or read by Gemini."""
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

LOG = logging.getLogger(__name__)
_worker = threading.Lock()
_whisper_models = {}


def ffmpeg_binary():
    binary = os.getenv("FFMPEG_BINARY") or shutil.which("ffmpeg")
    if binary:
        return binary
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def _decode(path, args):
    return subprocess.run(
        [
            ffmpeg_binary(),
            "-nostdin",
            "-loglevel",
            "error",
            "-threads",
            "1",
            "-protocol_whitelist",
            "file,pipe",
            "-i",
            str(path),
            *args,
        ],
        capture_output=True,
        timeout=120,
        check=True,
    )


def _get_whisper_model(model_path: str):
    from pywhispercpp.model import Model

    model = _whisper_models.get(model_path)
    if model is None:
        model = Model(model_path, n_threads=2, language="auto", print_progress=False, print_realtime=False)
        _whisper_models[model_path] = model
    return model


def _speech(path):
    import numpy as np

    try:
        raw = _decode(
            path,
            ["-map", "0:a:0", "-t", "1200", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"],
        ).stdout
    except subprocess.CalledProcessError as exc:
        if b"matches no streams" in exc.stderr:
            return "No audio track."
        raise
    samples = np.frombuffer(raw, dtype="<i2")
    if not samples.size or max(abs(int(samples.min())), abs(int(samples.max()))) < 32:
        return "No audible speech detected."
    local_model = Path(__file__).resolve().parents[1] / "data" / "ggml-tiny-q5_1.bin"
    model_path = os.getenv("WHISPER_MODEL_PATH") or str(local_model if local_model.is_file() else "/opt/instaclip/ggml-tiny-q5_1.bin")
    if not Path(model_path).is_file():
        raise FileNotFoundError("Local speech model is missing")
    model = _get_whisper_model(model_path)
    segments = model.transcribe(samples.astype(np.float32) / 32768)
    return " ".join(seg.text.strip() for seg in segments if seg.text.strip()) or "No speech detected."


def _tessdata_dir():
    for candidate in (
        os.getenv("TESSDATA_PREFIX"),
        "/usr/share/tesseract-ocr/5/tessdata",
        "/usr/share/tesseract-ocr/4.00/tessdata",
        "/usr/share/tessdata",
    ):
        if candidate and Path(candidate).is_dir():
            return candidate
    return None


def _screen(path, folder):
    import tesserocr
    from PIL import Image

    # Include the first frame even for very short clips. Bound the total number of images on disk.
    _decode(
        path,
        [
            "-an",
            "-vf",
            "select=isnan(prev_selected_t)+gte(t-prev_selected_t\\,2),scale='min(900,iw)':-2",
            "-fps_mode",
            "vfr",
            "-frames:v",
            "180",
            "-threads",
            "1",
            str(folder / "%04d.jpg"),
        ],
    )
    frames = sorted(folder.glob("*.jpg"))
    if not frames:
        raise ValueError("No frames decoded")
    lines, seen = [], set()
    tess_kwargs = {"lang": os.getenv("OCR_LANGUAGES", "eng"), "psm": tesserocr.PSM.SPARSE_TEXT}
    tessdata = _tessdata_dir()
    if tessdata:
        tess_kwargs["path"] = tessdata
    with tesserocr.PyTessBaseAPI(**tess_kwargs) as api:
        for frame in frames:
            with Image.open(frame) as image:
                api.SetImage(image)
                for line in api.GetUTF8Text().splitlines():
                    line = " ".join(line.split())
                    key = line.casefold()
                    if key and key not in seen and re.search(r"\w{2}", line):
                        seen.add(key)
                        lines.append(line)
    return "\n".join(lines) or "No readable text detected in sampled frames."


def extract_missing(path, *, speech=True, screen=True):
    """An unavailable engine leaves that field unset, independently of the other engine."""
    result = {}
    with _worker, tempfile.TemporaryDirectory(prefix="instaclip-frames-") as tmp:
        for key, requested, extract in (
            ("transcript", speech, lambda: _speech(path)),
            ("on_screen_text", screen, lambda: _screen(path, Path(tmp))),
        ):
            if requested:
                try:
                    result[key] = extract()
                except Exception as exc:
                    LOG.warning("Local %s extraction failed (%s)", key, type(exc).__name__)
    return result
