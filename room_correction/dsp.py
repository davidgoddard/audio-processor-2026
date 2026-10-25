"""Measurement analysis and causal FIR design for the room-correction app.

The measurement stage estimates only the repeatable magnitude response. Room
phase and late reverberation are deliberately not inverted because doing so
from one microphone position is unstable. The final minimum-phase FIR is
always verified after truncation to the length CamillaDSP actually loads.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
from typing import Sequence

import numpy as np
from scipy.io import wavfile
from scipy import signal

EPS = 1e-12


@dataclass(frozen=True)
class CorrectionSettings:
    sample_rate: int = 44100
    ir_length: int = 4096
    correction_low_hz: float = 30.0
    correction_high_hz: float = 16000.0
    smoothing_fraction: float = 6.0
    strength: float = 1.0
    max_boost_db: float = 9.0
    max_cut_db: float = 18.0
    transition_octaves: float = 0.5
    response_tail_seconds: float = 0.5
    regularization_db: float = -80.0
    # A negative value permits the final FIR response to exceed unity.  This
    # trades clipping risk for playback level when curves contain large boosts.
    output_headroom_db: float = -12.0
    bypass_match_low_hz: float = 500.0
    bypass_match_high_hz: float = 2000.0

    def validate(self):
        nyquist = self.sample_rate / 2.0
        if self.sample_rate < 8000:
            raise ValueError("sample_rate must be at least 8000 Hz")
        if self.ir_length < 256 or self.ir_length & (self.ir_length - 1):
            raise ValueError("ir_length must be a power of two and at least 256")
        if not 0 < self.correction_low_hz < self.correction_high_hz < nyquist:
            raise ValueError("correction limits must be ordered and below Nyquist")
        if self.smoothing_fraction <= 0:
            raise ValueError("smoothing_fraction must be positive")
        if not 0 <= self.strength <= 1.25:
            raise ValueError("strength must be between 0 and 1.25")
        if self.max_boost_db < 0 or self.max_cut_db < 0:
            raise ValueError("boost and cut limits cannot be negative")
        if not -20 <= self.output_headroom_db <= 30:
            raise ValueError("output_headroom_db must be between -20 and 30 dB")
        if self.transition_octaves <= 0 or self.response_tail_seconds < 0:
            raise ValueError("invalid transition or response-tail setting")
        if not 20 <= self.bypass_match_low_hz < self.bypass_match_high_hz <= min(20000, nyquist):
            raise ValueError("bypass match limits must be ordered within the audible band")
        return self


def load_mono_wav(path):
    fs, data = wavfile.read(path)
    data = np.asarray(data)
    if data.dtype.kind == "u":
        midpoint = float(np.iinfo(data.dtype).max + 1) / 2
        data = (data.astype(np.float64) - midpoint) / midpoint
    elif data.dtype.kind == "i":
        scale = float(max(abs(np.iinfo(data.dtype).min), np.iinfo(data.dtype).max))
        data = data.astype(np.float64) / scale
    else:
        data = data.astype(np.float64)
    if data.ndim == 2:
        data = np.mean(data, axis=1)
    if data.ndim != 1 or not data.size or not np.all(np.isfinite(data)):
        raise ValueError(f"{path}: expected a finite, non-empty WAV")
    return int(fs), data


def _next_pow2(value):
    return 1 << (int(value) - 1).bit_length()


def _correlation_signal(x, fs):
    nyquist = fs / 2
    sos = signal.butter(
        4, [max(20, nyquist * .002), min(16000, nyquist * .9)],
        btype="bandpass", fs=fs, output="sos"
    )
    return signal.sosfiltfilt(sos, x)


def estimate_delay(reference, recording, fs):
    """Return recording delay in samples and normalized correlation score."""
    ref = _correlation_signal(reference, fs)
    rec = _correlation_signal(recording, fs)
    ref /= np.linalg.norm(ref) + EPS
    rec /= np.linalg.norm(rec) + EPS
    correlation = signal.correlate(rec, ref, mode="full", method="fft")
    peak = int(np.argmax(correlation))
    return peak - (len(ref) - 1), float(correlation[peak])


def _aligned_segment(recording, lag, length):
    out = np.zeros(length, dtype=np.float64)
    src_start, dst_start = max(lag, 0), max(-lag, 0)
    count = min(len(recording) - src_start, length - dst_start)
    if count > 0:
        out[dst_start:dst_start + count] = recording[src_start:src_start + count]
    return out


def fractional_octave_smooth(frequencies, values_db, fraction, low_hz, high_hz):
    frequencies = np.asarray(frequencies, dtype=np.float64)
    values = np.asarray(values_db, dtype=np.float64)
    result = values.copy()
    valid = np.flatnonzero((frequencies > 0) & (frequencies >= low_hz) & (frequencies <= high_hz))
    if not valid.size:
        return result
    log_frequency = np.log2(np.maximum(frequencies, EPS))
    half_width = .5 / fraction
    cumulative = np.concatenate(([0.0], np.cumsum(values)))
    for index in valid:
        left = int(np.searchsorted(log_frequency, log_frequency[index] - half_width, side="left"))
        right = int(np.searchsorted(log_frequency, log_frequency[index] + half_width, side="right"))
        if right > left:
            result[index] = (cumulative[right] - cumulative[left]) / (right - left)
    return result


def _load_calibration(path, frequencies):
    if not path:
        return np.zeros_like(frequencies)
    rows = np.loadtxt(path, comments=("#", "*", ";"), usecols=(0, 1), ndmin=2)
    rows = rows[np.argsort(rows[:, 0])]
    if len(rows) < 2 or np.any(rows[:, 0] <= 0):
        raise ValueError("microphone calibration needs two positive-frequency rows")
    return np.interp(np.log(np.maximum(frequencies, rows[0, 0])), np.log(rows[:, 0]), rows[:, 1])


def _log_median(frequencies, values, low, high):
    return float(np.median(np.interp(np.geomspace(low, high, 2048), frequencies, values)))


def analyse_measurements(reference, recordings, settings, microphone_calibration=None):
    settings.validate()
    if not recordings:
        raise ValueError("at least one recording is required")
    if np.max(np.abs(reference)) < 1e-6:
        raise ValueError("reference chirp is silent")
    segment_length = len(reference) + round(settings.response_tail_seconds * settings.sample_rate)
    fft_length = _next_pow2(segment_length)
    reference_padded = np.zeros(segment_length)
    reference_padded[:len(reference)] = reference / (np.max(np.abs(reference)) + EPS)
    reference_fft = np.fft.rfft(reference_padded, fft_length)
    reference_power = np.abs(reference_fft) ** 2
    regularization = np.max(reference_power) * 10 ** (settings.regularization_db / 10)
    frequencies = np.fft.rfftfreq(fft_length, 1 / settings.sample_rate)
    responses, delays, scores = [], [], []
    for recording in recordings:
        if np.max(np.abs(recording)) < 1e-6:
            raise ValueError("a recording is silent")
        lag, score = estimate_delay(reference, recording, settings.sample_rate)
        if lag >= len(recording) or lag <= -len(reference):
            raise ValueError("reference chirp could not be located in a recording")
        aligned = _aligned_segment(recording, lag, segment_length)
        recording_fft = np.fft.rfft(aligned, fft_length)
        transfer = recording_fft * np.conj(reference_fft) / (reference_power + regularization)
        responses.append(20 * np.log10(np.maximum(np.abs(transfer), EPS)))
        delays.append(lag)
        scores.append(score)
    response_db = np.median(np.vstack(responses), axis=0)
    response_db -= _load_calibration(microphone_calibration, frequencies)
    response_db = fractional_octave_smooth(
        frequencies, response_db, settings.smoothing_fraction,
        settings.correction_low_hz / 2,
        min(settings.correction_high_hz * 1.5, settings.sample_rate / 2),
    )
    reference_level_db = _log_median(
        frequencies, response_db, settings.correction_low_hz, settings.correction_high_hz
    )
    response_db -= reference_level_db
    return {
        "frequencies": frequencies,
        "measured_db": response_db,
        # Retain the scalar which was removed to make the response graph
        # relative. A stereo render uses the difference between the two
        # scalars to preserve the measured left/right acoustic balance.
        "reference_level_db": np.asarray(reference_level_db),
        "delays_samples": np.asarray(delays, dtype=np.int64),
        "correlation_scores": np.asarray(scores),
    }


def interpolate_house_curve(points, frequencies):
    if not points:
        return np.zeros_like(frequencies)
    parsed = sorted((float(p["frequency"]), float(p["gain_db"])) for p in points)
    source_f = np.asarray([p[0] for p in parsed])
    source_db = np.asarray([p[1] for p in parsed])
    if len(source_f) < 2 or np.any(source_f <= 0) or np.any(np.diff(source_f) <= 0):
        raise ValueError("house curve needs two unique positive frequencies")
    if np.max(np.abs(source_db)) > 30:
        raise ValueError("house curve points are limited to +/-30 dB")
    return np.interp(np.log(np.maximum(frequencies, source_f[0])), np.log(source_f), source_db)


def _band_weight(frequencies, settings):
    low, high, width = settings.correction_low_hz, settings.correction_high_hz, settings.transition_octaves
    weight = np.ones_like(frequencies)
    low_start, high_end = low / 2 ** width, high * 2 ** width
    weight[frequencies <= low_start] = 0
    region = (frequencies > low_start) & (frequencies < low)
    position = np.log2(frequencies[region] / low_start) / width
    weight[region] = .5 - .5 * np.cos(np.pi * position)
    region = (frequencies > high) & (frequencies < high_end)
    position = np.log2(frequencies[region] / high) / width
    weight[region] = .5 + .5 * np.cos(np.pi * position)
    weight[frequencies >= high_end] = 0
    return weight


def minimum_phase_spectrum(magnitude):
    """Construct a minimum-phase rFFT spectrum using a real cepstrum."""
    magnitude = np.maximum(np.asarray(magnitude, dtype=np.float64), EPS)
    fft_length = 2 * (len(magnitude) - 1)
    full_log = np.concatenate((np.log(magnitude), np.log(magnitude[-2:0:-1])))
    cepstrum = np.fft.ifft(full_log).real
    minimum = np.zeros(fft_length)
    minimum[0] = cepstrum[0]
    minimum[1:fft_length // 2] = 2 * cepstrum[1:fft_length // 2]
    minimum[fft_length // 2] = cepstrum[fft_length // 2]
    return np.exp(np.fft.rfft(minimum))


def _design_fir_unscaled(frequencies, correction_db, settings):
    fft_length = _next_pow2(max(16384, settings.ir_length * 8))
    design_frequencies = np.fft.rfftfreq(fft_length, 1 / settings.sample_rate)
    desired_db = np.interp(design_frequencies, frequencies, correction_db)
    full_ir = np.fft.irfft(minimum_phase_spectrum(10 ** (desired_db / 20)), fft_length)
    impulse = full_ir[:settings.ir_length].copy()
    taper_start = int(settings.ir_length * .875)
    impulse[taper_start:] *= .5 + .5 * np.cos(np.linspace(0, np.pi, settings.ir_length - taper_start))
    actual = np.fft.rfft(impulse, fft_length)
    return impulse, design_frequencies, desired_db, actual


def _audible_peak(design_frequencies, spectrum, settings):
    audible = (design_frequencies >= 20) & (design_frequencies <= min(20000, settings.sample_rate / 2))
    return max(float(np.max(np.abs(spectrum[audible]))), EPS)


def _prepare_filter(measurement, settings, house_points, level_offset_db=0.0):
    frequencies = measurement["frequencies"]
    measured_db = np.asarray(measurement["measured_db"], dtype=np.float64) + float(level_offset_db)
    house_db = interpolate_house_curve(house_points or [], frequencies)
    base_db = np.clip(-settings.strength * measured_db, -settings.max_cut_db, settings.max_boost_db)
    weight = _band_weight(frequencies, settings)
    base_db, house_db = base_db * weight, house_db * weight
    correction_db = base_db + house_db
    impulse, actual_f, desired_db, actual_spectrum = _design_fir_unscaled(
        frequencies, correction_db, settings
    )
    return {
        "impulse": impulse,
        "frequencies": actual_f,
        "measurement_frequencies": frequencies,
        "measurement_db": measured_db,
        "house_db": house_db,
        "correction_db": correction_db,
        "desired_correction_db": desired_db,
        "actual_spectrum": actual_spectrum,
        "measurement_level_offset_db": float(level_offset_db),
    }


def _finalize_filter(prepared, settings, scale):
    impulse = prepared["impulse"] * scale
    actual_f = prepared["frequencies"]
    actual_spectrum = prepared["actual_spectrum"] * scale
    frequencies = prepared["measurement_frequencies"]
    measured_db = prepared["measurement_db"]
    house_db = prepared["house_db"]
    correction_db = prepared["correction_db"]
    measured = np.interp(actual_f, frequencies, measured_db)
    target = np.interp(actual_f, frequencies, house_db)
    actual_db = 20 * np.log10(np.maximum(np.abs(actual_spectrum), EPS))
    bypass_reference_gain_db = _log_median(
        actual_f, actual_db, settings.bypass_match_low_hz, settings.bypass_match_high_hz
    )
    desired_actual = np.interp(actual_f, frequencies, correction_db)
    offset = _log_median(
        actual_f, actual_db - desired_actual,
        settings.correction_low_hz, settings.correction_high_hz
    )
    actual_shape = actual_db - offset
    predicted = measured + actual_shape
    evaluation = (actual_f >= settings.correction_low_hz) & (actual_f <= settings.correction_high_hz)
    residual_rms = float(np.sqrt(np.mean((predicted[evaluation] - target[evaluation]) ** 2)))
    return {
        "impulse": impulse, "frequencies": actual_f, "measured_db": measured,
        "target_db": target, "desired_correction_db": prepared["desired_correction_db"],
        "actual_correction_db": actual_shape, "predicted_db": predicted,
        "residual_rms_db": residual_rms,
        "bypass_reference_gain_db": bypass_reference_gain_db,
        "measurement_level_offset_db": prepared["measurement_level_offset_db"],
        "headroom_scale_db": 20 * np.log10(max(float(scale), EPS)),
    }


def render_filter(measurement, settings, house_points=None):
    """Render one FIR in isolation.

    Stereo application code should use :func:`render_filter_pair` so that the
    two filters share one headroom scale and retain measured channel level.
    """
    settings.validate()
    prepared = _prepare_filter(measurement, settings, house_points)
    peak = _audible_peak(prepared["frequencies"], prepared["actual_spectrum"], settings)
    allowed = 10 ** (-settings.output_headroom_db / 20)
    return _finalize_filter(prepared, settings, allowed / peak)


def render_filter_pair(measurements, settings, house_points=None):
    """Render a stereo FIR pair with acoustic balance and shared headroom.

    Frequency-dependent corrections remain independent. Only a single scalar
    headroom gain is applied to both FIRs, so a peak in one channel cannot move
    the whole stereo image. When both measurements contain their retained
    absolute reference levels, their difference is included in the inverse.
    """
    settings.validate()
    sides = ("left", "right")
    if any(side not in measurements for side in sides):
        raise ValueError("a stereo render requires left and right measurements")

    have_levels = all("reference_level_db" in measurements[side] for side in sides)
    if have_levels:
        levels = {side: float(measurements[side]["reference_level_db"]) for side in sides}
        centre = sum(levels.values()) / len(levels)
        offsets = {side: levels[side] - centre for side in sides}
    else:
        # Backward compatibility for profiles analysed before relative channel
        # level was retained. Re-analysis upgrades those profiles.
        offsets = {side: 0.0 for side in sides}

    prepared = {
        side: _prepare_filter(measurements[side], settings, house_points, offsets[side])
        for side in sides
    }
    pair_peak = max(
        _audible_peak(item["frequencies"], item["actual_spectrum"], settings)
        for item in prepared.values()
    )
    allowed = 10 ** (-settings.output_headroom_db / 20)
    shared_scale = allowed / pair_peak
    return {
        side: _finalize_filter(prepared[side], settings, shared_scale)
        for side in sides
    }


def save_measurement(path, measurement):
    np.savez_compressed(path, **measurement)


def load_measurement(path):
    with np.load(path, allow_pickle=False) as data:
        return {name: data[name] for name in data.files}


def save_filter_files(prefix, sample_rate, result):
    prefix = Path(prefix)
    impulse = np.asarray(result["impulse"], dtype=np.float64)
    wavfile.write(str(prefix.with_suffix(".wav")), sample_rate, impulse.astype(np.float32))
    np.clip(np.rint(impulse * (2**31 - 1)), -(2**31), 2**31 - 1).astype("<i4").tofile(prefix.with_suffix(".raw"))


def save_matched_passthrough_files(prefix, sample_rate, ir_length, reference_gain_db):
    """Write a level-matched Dirac FIR; it changes gain but not frequency response."""
    gain = min(1.0, 10 ** (float(reference_gain_db) / 20))
    impulse = np.zeros(ir_length, dtype=np.float64)
    impulse[0] = gain
    save_filter_files(prefix, sample_rate, {"impulse": impulse})
    return gain


def save_analysis_json(path, result, count=700):
    frequencies = np.asarray(result["frequencies"])
    candidates = np.flatnonzero((frequencies >= 15) & (frequencies <= min(22000, frequencies[-1])))
    indices = np.unique(np.geomspace(max(candidates[0], 1), candidates[-1], count).astype(int))
    fields = ("frequencies", "measured_db", "target_db", "desired_correction_db", "actual_correction_db", "predicted_db")
    payload = {name: np.asarray(result[name])[indices].round(4).tolist() for name in fields}
    payload["residual_rms_db"] = round(float(result["residual_rms_db"]), 3)
    payload["bypass_reference_gain_db"] = round(float(result["bypass_reference_gain_db"]), 4)
    payload["measurement_level_offset_db"] = round(float(result.get("measurement_level_offset_db", 0)), 4)
    payload["headroom_scale_db"] = round(float(result.get("headroom_scale_db", 0)), 4)
    Path(path).write_text(json.dumps(payload, separators=(",", ":")))


def save_analysis_plot(path, result, title):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    f = result["frequencies"]
    shown = (f >= 20) & (f <= 20000)
    fig, axes = plt.subplots(2, 1, figsize=(11, 8), sharex=True)
    axes[0].semilogx(f[shown], result["measured_db"][shown], label="Measured")
    axes[0].semilogx(f[shown], result["target_db"][shown], label="Target / house curve")
    axes[0].semilogx(f[shown], result["predicted_db"][shown], label="Predicted with actual FIR")
    axes[0].set_title(f"{title} — measured and corrected")
    axes[0].set_ylabel("Relative level (dB)")
    axes[0].grid(True, which="both", linestyle=":")
    axes[0].legend()
    axes[1].semilogx(f[shown], result["desired_correction_db"][shown], label="Requested correction")
    axes[1].semilogx(f[shown], result["actual_correction_db"][shown], label="Actual FIR")
    axes[1].set_title(
        f"FIR verification — residual RMS {result['residual_rms_db']:.2f} dB; "
        f"A/B reference gain {result['bypass_reference_gain_db']:.2f} dB"
    )
    axes[1].set_xlabel("Frequency (Hz)")
    axes[1].set_ylabel("Relative gain (dB)")
    axes[1].set_xlim(20, 20000)
    axes[1].set_xticks([20, 30, 100, 1000, 10000, 20000])
    axes[1].set_xticklabels(["20 Hz", "30 Hz", "100 Hz", "1 kHz", "10 kHz", "20 kHz"])
    axes[1].grid(True, which="both", linestyle=":")
    axes[1].legend()
    fig.tight_layout()
    fig.savefig(path, dpi=140)
    plt.close(fig)


def settings_from_dict(values):
    allowed = asdict(CorrectionSettings()).keys()
    return CorrectionSettings(**{k: values[k] for k in allowed if values and k in values}).validate()
