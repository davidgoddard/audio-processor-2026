#!/usr/bin/env python3
"""Generate the README's DSP figures from a real retained profile.

Run this on the Raspberry Pi, where the project's scientific Python
dependencies are installed. The default uses the Lounge left-channel data
because it has three microphone positions and a Flat house curve.
"""

import argparse
import json
from pathlib import Path
import shutil
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from scipy import signal

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from room_correction.dsp import estimate_delay, load_mono_wav


def input_figure(root, profile_dir, side, output_dir):
    reference_path = root / "chirp_8s_log.wav"
    suffixes = (f"*-{side}.wav", "*_L.wav" if side == "left" else "*_R.wav")
    recordings = []
    for suffix in suffixes:
        recordings.extend(profile_dir.glob(f"recording-{suffix}"))
    recording_path = sorted(set(recordings))[0]
    fs, reference = load_mono_wav(reference_path)
    recording_fs, recording = load_mono_wav(recording_path)
    if fs != recording_fs:
        raise ValueError("reference and recording sample rates differ")
    lag, score = estimate_delay(reference, recording, fs)

    figure, axes = plt.subplots(3, 1, figsize=(12, 9))
    stride = max(1, len(reference) // 6000)
    time = np.arange(len(reference))[::stride] / fs
    axes[0].plot(time, reference[::stride], linewidth=.6)
    axes[0].set(title="Reference: eight-second logarithmic chirp", ylabel="Amplitude")
    axes[0].grid(True, linestyle=":")

    stride = max(1, len(recording) // 7000)
    time = np.arange(len(recording))[::stride] / fs
    axes[1].plot(time, recording[::stride], linewidth=.6, color="#2878b5")
    axes[1].axvline(lag / fs, color="#d1495b", linestyle="--", label=f"Detected start: {lag} samples")
    axes[1].set(title=f"Microphone recording ({recording_path.name}); normalized correlation {score:.3f}", ylabel="Amplitude")
    axes[1].legend()
    axes[1].grid(True, linestyle=":")

    frequencies, times, spectrum = signal.spectrogram(
        reference, fs=fs, window="hann", nperseg=4096, noverlap=3072,
        scaling="spectrum", mode="magnitude",
    )
    spectrum_db = 20 * np.log10(np.maximum(spectrum, 1e-12))
    spectrum_db -= np.max(spectrum_db)
    mesh = axes[2].pcolormesh(times, frequencies, spectrum_db, shading="auto", vmin=-70, vmax=0, cmap="magma")
    axes[2].set_yscale("log")
    axes[2].set_ylim(20, 20000)
    axes[2].set(title="Reference spectrogram: energy traverses the audible band", xlabel="Time (seconds)", ylabel="Frequency (Hz)")
    figure.colorbar(mesh, ax=axes[2], label="Relative magnitude (dB)")
    figure.tight_layout()
    figure.savefig(output_dir / "measurement-input.png", dpi=150)
    plt.close(figure)


def result_figure(profile_dir, side, output_dir):
    analysis_path = profile_dir / f"analysis-{side}.json"
    data = json.loads(analysis_path.read_text())
    frequencies = np.asarray(data["frequencies"])
    shown = (frequencies >= 20) & (frequencies <= 20000)

    figure, axes = plt.subplots(2, 1, figsize=(12, 8), sharex=True)
    axes[0].semilogx(frequencies[shown], np.asarray(data["measured_db"])[shown], label="Measured room/system")
    axes[0].semilogx(frequencies[shown], np.asarray(data["target_db"])[shown], label="Target / house curve")
    axes[0].semilogx(frequencies[shown], np.asarray(data["predicted_db"])[shown], label="Predicted using saved FIR")
    axes[0].set(title="Input response and verified predicted output", ylabel="Relative level (dB)")
    axes[0].grid(True, which="both", linestyle=":")
    axes[0].legend()

    axes[1].semilogx(frequencies[shown], np.asarray(data["desired_correction_db"])[shown], label="Requested inverse")
    axes[1].semilogx(frequencies[shown], np.asarray(data["actual_correction_db"])[shown], label="Actual finite FIR")
    axes[1].set(
        title=(f"Requested versus realized correction; residual RMS {data['residual_rms_db']:.3f} dB; "
               f"A/B reference gain {data.get('bypass_reference_gain_db', 0):.2f} dB"),
        xlabel="Frequency (Hz)", ylabel="Relative gain (dB)",
    )
    axes[1].set_xlim(20, 20000)
    axes[1].set_xticks([20, 30, 100, 1000, 10000, 20000])
    axes[1].set_xticklabels(["20 Hz", "30 Hz", "100 Hz", "1 kHz", "10 kHz", "20 kHz"])
    axes[1].grid(True, which="both", linestyle=":")
    axes[1].legend()
    figure.tight_layout()
    figure.savefig(output_dir / "correction-result.png", dpi=150)
    plt.close(figure)

    source_plot = profile_dir / f"analysis-{side}.png"
    if source_plot.exists():
        shutil.copyfile(source_plot, output_dir / "processor-verification.png")


def impulse_figure(profile_dir, side, output_dir):
    fs, impulse = load_mono_wav(profile_dir / f"impulse-{side}.wav")
    time_ms = np.arange(len(impulse)) / fs * 1000
    energy = np.cumsum(impulse ** 2)
    energy /= max(energy[-1], 1e-20)
    fft_length = 32768
    frequencies = np.fft.rfftfreq(fft_length, 1 / fs)
    magnitude_db = 20 * np.log10(np.maximum(np.abs(np.fft.rfft(impulse, fft_length)), 1e-12))
    audible = (frequencies >= 20) & (frequencies <= 20000)
    magnitude_db -= np.median(magnitude_db[audible])

    figure, axes = plt.subplots(3, 1, figsize=(12, 9))
    axes[0].plot(time_ms, impulse, linewidth=.7)
    axes[0].set(title=f"Causal {len(impulse)}-tap output FIR ({len(impulse) / fs * 1000:.1f} ms)", ylabel="Coefficient")
    axes[0].grid(True, linestyle=":")
    axes[1].plot(time_ms, energy, color="#2a9d8f")
    axes[1].set(title="Cumulative FIR energy", ylabel="Fraction", ylim=(-.02, 1.02))
    axes[1].grid(True, linestyle=":")
    axes[2].semilogx(frequencies[audible], magnitude_db[audible], color="#e76f51")
    axes[2].set(title="FFT of the exact saved FIR", xlabel="Frequency (Hz)", ylabel="Relative gain (dB)")
    axes[2].grid(True, which="both", linestyle=":")
    figure.tight_layout()
    figure.savefig(output_dir / "fir-output.png", dpi=150)
    plt.close(figure)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=Path(__file__).resolve().parents[1], type=Path)
    parser.add_argument("--profile", default="Lounge")
    parser.add_argument("--side", choices=("left", "right"), default="left")
    args = parser.parse_args()
    root = args.root.resolve()
    profile_dir = root / "uploads" / args.profile
    output_dir = root / "docs" / "images"
    output_dir.mkdir(parents=True, exist_ok=True)
    input_figure(root, profile_dir, args.side, output_dir)
    result_figure(profile_dir, args.side, output_dir)
    impulse_figure(profile_dir, args.side, output_dir)
    print(f"README figures written to {output_dir}")


if __name__ == "__main__":
    main()
