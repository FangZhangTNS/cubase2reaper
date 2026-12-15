"""Audio PCM hash, null-test residual, lag correlation, and LUFS verification."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import math
from pathlib import Path
from typing import Any

import numpy as np
import pyloudnorm as pyln
from scipy.signal import correlate
import soundfile as sf


@dataclass(slots=True)
class AudioDiffReport:
    status: str  # PASS | WARN | FAIL
    gate_level: str  # L1 | L2 | L3
    exact_file_sha256_match: bool
    exact_pcm_sha256_match: bool
    ref_pcm_sha256: str
    cand_pcm_sha256: str
    sample_rate_ref: int
    sample_rate_cand: int
    channels_ref: int
    channels_cand: int
    frames_ref: int
    frames_cand: int
    estimated_lag_samples: int
    estimated_lag_ms: float
    pearson_r: float
    null_residual_rms_dbfs: float
    max_abs_error: float
    ref_lufs: float | None
    cand_lufs: float | None
    lufs_delta_db: float | None
    ref_peak_dbfs: float
    cand_peak_dbfs: float
    notes: list[str]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _dbfs(val: float) -> float:
    if val <= 1e-12:
        return -240.0
    return 20.0 * math.log10(val)


def _measure_lufs(audio: np.ndarray, sr: int) -> float | None:
    if len(audio) < int(sr * 0.4):
        return None
    try:
        meter = pyln.Meter(sr)
        val = float(meter.integrated_loudness(audio))
        if math.isfinite(val):
            return val
    except Exception:
        return None
    return None


def _estimate_lag_samples(ref_mono: np.ndarray, cand_mono: np.ndarray, sr: int, max_lag_sec: float = 1.0) -> int:
    """Estimate integer sample lag (positive means cand is delayed relative to ref)."""
    # Expand FFT cross-correlation window when searching larger Left-Locator offsets
    target_win = max(int(sr * 15), int(sr * (max_lag_sec * 2.0 + 5.0)))
    win = min(len(ref_mono), len(cand_mono), target_win)
    if win < 64:
        return 0
    a = ref_mono[:win] - float(np.mean(ref_mono[:win]))
    b = cand_mono[:win] - float(np.mean(cand_mono[:win]))
    if float(np.max(np.abs(a))) < 1e-9 or float(np.max(np.abs(b))) < 1e-9:
        return 0
    corr = correlate(b, a, mode="full", method="fft")
    center = win - 1
    max_lag = min(int(sr * max_lag_sec), win - 1)
    lo = center - max_lag
    hi = center + max_lag + 1
    best_idx = int(np.argmax(np.abs(corr[lo:hi]))) + lo
    return best_idx - center


def compare_audio(
    ref_path: str | Path,
    cand_path: str | Path,
    gate_level: str = "L1",
    max_lag_sec: float = 1.0,
) -> AudioDiffReport:
    """Compare two audio renders across PCM hash, null-test residual, lag, and LUFS."""
    assert gate_level in ("L1", "L2", "L3"), f"Unsupported gate_level: {gate_level}"
    assert max_lag_sec >= 0.0, f"max_lag_sec must be >= 0: {max_lag_sec}"
    rp = Path(ref_path)
    cp = Path(cand_path)
    assert rp.is_file(), f"Reference audio not found: {rp}"
    assert cp.is_file(), f"Candidate audio not found: {cp}"

    exact_file_match = _sha256_file(rp) == _sha256_file(cp)

    ref_data, sr_ref = sf.read(str(rp), dtype="float64", always_2d=True)
    cand_data, sr_cand = sf.read(str(cp), dtype="float64", always_2d=True)

    notes: list[str] = []
    if sr_ref != sr_cand:
        notes.append(f"Sample rate mismatch: ref={sr_ref}Hz vs cand={sr_cand}Hz")

    frames_ref, ch_ref = ref_data.shape
    frames_cand, ch_cand = cand_data.shape
    has_nonfinite = not (bool(np.all(np.isfinite(ref_data))) and bool(np.all(np.isfinite(cand_data))))
    is_empty = frames_ref == 0 or frames_cand == 0 or ch_ref == 0 or ch_cand == 0
    if has_nonfinite:
        notes.append("Non-finite (NaN/Inf) samples detected in audio buffer")
    if is_empty:
        notes.append(f"Empty audio buffer: ref={frames_ref} frames vs cand={frames_cand} frames")

    ch_common = min(ch_ref, ch_cand)
    if ch_ref != ch_cand:
        notes.append(f"Channel count mismatch: ref={ch_ref} vs cand={ch_cand}; comparing first {ch_common}ch")

    ref_c = ref_data[:, :ch_common]
    cand_c = cand_data[:, :ch_common]

    # Exact quantized PCM hash on full unsliced buffers (requires finite, non-empty, identical sr/ch/frames)
    ref_pcm_hash = hashlib.sha256(np.ascontiguousarray(ref_data, dtype=np.float32).tobytes()).hexdigest()
    cand_pcm_hash = hashlib.sha256(np.ascontiguousarray(cand_data, dtype=np.float32).tobytes()).hexdigest()
    exact_pcm_match = (
        not has_nonfinite
        and not is_empty
        and (sr_ref == sr_cand)
        and (ch_ref == ch_cand)
        and (frames_ref == frames_cand)
        and (ref_pcm_hash == cand_pcm_hash)
    )

    if has_nonfinite or is_empty:
        return AudioDiffReport(
            status="FAIL",
            gate_level=gate_level,
            exact_file_sha256_match=exact_file_match,
            exact_pcm_sha256_match=False,
            ref_pcm_sha256=ref_pcm_hash,
            cand_pcm_sha256=cand_pcm_hash,
            sample_rate_ref=sr_ref,
            sample_rate_cand=sr_cand,
            channels_ref=ch_ref,
            channels_cand=ch_cand,
            frames_ref=frames_ref,
            frames_cand=frames_cand,
            estimated_lag_samples=0,
            estimated_lag_ms=0.0,
            pearson_r=0.0,
            null_residual_rms_dbfs=0.0,
            max_abs_error=1.0,
            ref_lufs=None,
            cand_lufs=None,
            lufs_delta_db=None,
            ref_peak_dbfs=-240.0,
            cand_peak_dbfs=-240.0,
            notes=notes,
        )

    ref_mono = np.mean(ref_c, axis=1)
    cand_mono = np.mean(cand_c, axis=1)
    lag_samples = 0 if exact_pcm_match else _estimate_lag_samples(ref_mono, cand_mono, sr_ref, max_lag_sec=max_lag_sec)
    lag_ms = (lag_samples / sr_ref) * 1000.0 if sr_ref > 0 else 0.0

    # Align buffers by estimated lag for residual & correlation measurement
    if lag_samples > 0:
        a_aligned = ref_c[: max(0, min(len(ref_c), len(cand_c) - lag_samples))]
        b_aligned = cand_c[lag_samples : lag_samples + len(a_aligned)]
    elif lag_samples < 0:
        shift = -lag_samples
        b_aligned = cand_c[: max(0, min(len(cand_c), len(ref_c) - shift))]
        a_aligned = ref_c[shift : shift + len(b_aligned)]
    else:
        n_common = min(len(ref_c), len(cand_c))
        a_aligned = ref_c[:n_common]
        b_aligned = cand_c[:n_common]

    if len(a_aligned) == 0:
        pearson_r = 0.0
        residual_rms_db = 0.0
        max_abs_err = 1.0
        notes.append("No overlapping samples after alignment")
    else:
        diff = a_aligned - b_aligned
        rms_err = float(np.sqrt(np.mean(diff * diff)))
        residual_rms_db = _dbfs(rms_err)
        max_abs_err = float(np.max(np.abs(diff)))

        a_flat = a_aligned.ravel()
        b_flat = b_aligned.ravel()
        a_std = float(np.std(a_flat))
        b_std = float(np.std(b_flat))
        if a_std < 1e-12 and b_std < 1e-12:
            pearson_r = 1.0 if max_abs_err <= 1e-9 else 0.0
        elif a_std < 1e-12 or b_std < 1e-12:
            pearson_r = 0.0
        else:
            pearson_r = float(np.corrcoef(a_flat, b_flat)[0, 1])

    ref_lufs = _measure_lufs(ref_c, sr_ref)
    cand_lufs = _measure_lufs(cand_c, sr_cand)
    lufs_delta = (
        abs(ref_lufs - cand_lufs) if (ref_lufs is not None and cand_lufs is not None) else None
    )

    ref_peak_db = _dbfs(float(np.max(np.abs(ref_c)))) if len(ref_c) else -240.0
    cand_peak_db = _dbfs(float(np.max(np.abs(cand_c)))) if len(cand_c) else -240.0

    # Evaluate gate (channel mismatch or severe truncation must never false-pass)
    max_frames = max(frames_ref, frames_cand, 1)
    frame_ratio = min(frames_ref, frames_cand) / max_frames
    frame_diff = abs(frames_ref - frames_cand)
    l1_len_ok = frame_ratio >= 0.99 and frame_diff <= max(256, int(sr_ref * 0.05))
    l23_len_ok = frame_ratio >= 0.95
    if not l23_len_ok:
        notes.append(f"Severe length mismatch: ref={frames_ref} frames vs cand={frames_cand} frames (ratio={frame_ratio:.3f})")

    status = "FAIL"
    if sr_ref != sr_cand or ch_ref != ch_cand:
        status = "FAIL"
    elif gate_level == "L1":
        if exact_pcm_match or (l1_len_ok and lag_samples == 0 and residual_rms_db <= -80.0 and max_abs_err <= 1e-4):
            status = "PASS"
        elif l23_len_ok and abs(lag_ms) <= 1.0 and residual_rms_db <= -60.0:
            status = "WARN"
    elif gate_level == "L2":
        lufs_ok = (ref_lufs is None and cand_lufs is None) or (lufs_delta is not None and lufs_delta <= 0.2)
        if l23_len_ok and abs(lag_ms) <= 1.0 and pearson_r >= 0.995 and residual_rms_db <= -40.0 and lufs_ok:
            status = "PASS"
        elif l23_len_ok and abs(lag_ms) <= 2.0 and pearson_r >= 0.98 and lufs_ok:
            status = "WARN"
    else:  # L3
        lufs_ok = (ref_lufs is None and cand_lufs is None) or (lufs_delta is not None and lufs_delta <= 0.5)
        peak_diff = abs(ref_peak_db - cand_peak_db)
        peak_ok = peak_diff <= 0.5
        if l23_len_ok and abs(lag_ms) <= 5.0 and pearson_r >= 0.95 and lufs_ok and peak_ok:
            status = "PASS"
        elif l23_len_ok and abs(lag_ms) <= 10.0 and pearson_r >= 0.85 and lufs_ok and peak_diff <= 2.0:
            status = "WARN"

    return AudioDiffReport(
        status=status,
        gate_level=gate_level,
        exact_file_sha256_match=exact_file_match,
        exact_pcm_sha256_match=exact_pcm_match,
        ref_pcm_sha256=ref_pcm_hash,
        cand_pcm_sha256=cand_pcm_hash,
        sample_rate_ref=sr_ref,
        sample_rate_cand=sr_cand,
        channels_ref=ch_ref,
        channels_cand=ch_cand,
        frames_ref=frames_ref,
        frames_cand=frames_cand,
        estimated_lag_samples=lag_samples,
        estimated_lag_ms=round(lag_ms, 4),
        pearson_r=round(pearson_r, 6),
        null_residual_rms_dbfs=round(residual_rms_db, 2),
        max_abs_error=round(max_abs_err, 8),
        ref_lufs=round(ref_lufs, 3) if ref_lufs is not None else None,
        cand_lufs=round(cand_lufs, 3) if cand_lufs is not None else None,
        lufs_delta_db=round(lufs_delta, 3) if lufs_delta is not None else None,
        ref_peak_dbfs=round(ref_peak_db, 2),
        cand_peak_dbfs=round(cand_peak_db, 2),
        notes=notes,
    )


def report_to_dict(report: AudioDiffReport) -> dict[str, Any]:
    return asdict(report)
