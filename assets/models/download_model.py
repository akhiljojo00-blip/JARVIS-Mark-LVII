"""
Download official Google MediaPipe Hand Landmarker model asset.

Asset Source:
  https://storage.googleapis.com/mediapipe-models/hand_landmarker/hand_landmarker/float16/latest/hand_landmarker.task

Size: ~7.8 MB (float16 bundle)
"""
from __future__ import annotations

import os
import sys
import urllib.request
from pathlib import Path

MODEL_URL = "https://storage.googleapis.com/mediapipe-models/hand_landmarker/hand_landmarker/float16/latest/hand_landmarker.task"
MODEL_DIR = Path(__file__).resolve().parent
MODEL_PATH = MODEL_DIR / "hand_landmarker.task"
MIN_EXPECTED_SIZE = 5_000_000  # ~5 MB minimum valid bundle size


def ensure_model(force: bool = False, verbose: bool = True) -> Path:
    """Download the model bundle if it does not already exist and is non-empty.
    
    Returns:
        Path to the verified hand_landmarker.task bundle.
    Raises:
        RuntimeError: if download fails or verified size is invalid.
    """
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    if not force and MODEL_PATH.exists() and MODEL_PATH.stat().st_size >= MIN_EXPECTED_SIZE:
        if verbose:
            print(f"[AirControl] Model asset present: {MODEL_PATH} ({MODEL_PATH.stat().st_size:,} bytes)")
        return MODEL_PATH

    tmp_path = MODEL_PATH.with_suffix(".tmp")
    if verbose:
        print(f"[AirControl] Downloading Hand Landmarker model from:\n  {MODEL_URL}")

    try:
        req = urllib.request.Request(
            MODEL_URL,
            headers={"User-Agent": "JARVIS-AirControl/1.0"}
        )
        with urllib.request.urlopen(req, timeout=30) as response, open(tmp_path, "wb") as out_file:
            total_size = int(response.headers.get("Content-Length", 0))
            downloaded = 0
            chunk_size = 64 * 1024

            while True:
                chunk = response.read(chunk_size)
                if not chunk:
                    break
                out_file.write(chunk)
                downloaded += len(chunk)
                if verbose and total_size > 0:
                    pct = (downloaded / total_size) * 100
                    sys.stdout.write(f"\r[AirControl] Progress: {downloaded:,} / {total_size:,} bytes ({pct:.1f}%)")
                    sys.stdout.flush()

        if verbose:
            sys.stdout.write("\n")

        size = tmp_path.stat().st_size
        if size < MIN_EXPECTED_SIZE:
            tmp_path.unlink(missing_ok=True)
            raise RuntimeError(f"Downloaded model bundle is too small ({size} bytes). Download may have been truncated.")

        os.replace(tmp_path, MODEL_PATH)
        if verbose:
            print(f"[AirControl] Model asset successfully installed: {MODEL_PATH} ({size:,} bytes)")
        return MODEL_PATH

    except Exception as e:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(f"Failed to download MediaPipe Hand Landmarker model: {e}") from e


if __name__ == "__main__":
    force_download = "--force" in sys.argv[1:]
    try:
        ensure_model(force=force_download, verbose=True)
    except Exception as err:
        print(f"Error: {err}", file=sys.stderr)
        sys.exit(1)
