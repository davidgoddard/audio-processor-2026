"""Command-line interface used by the web server."""

import argparse
import json
from pathlib import Path

from .dsp import (
    analyse_measurements, load_measurement, load_mono_wav, render_filter,
    render_filter_pair,
    save_analysis_json, save_analysis_plot, save_filter_files,
    save_matched_passthrough_files, save_measurement, settings_from_dict,
)


def _read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


def _profile(profile_dir):
    return _read_json(Path(profile_dir) / "profile.json", {})


def _settings(profile_dir):
    return settings_from_dict(_profile(profile_dir).get("correction"))


def _house_points(profile_dir, house_file):
    profile = _profile(profile_dir)
    library = _read_json(house_file, {"curves": {}})
    name = profile.get("house_curve") or (library.get("assignments") or {}).get(Path(profile_dir).name) or "Flat"
    curves = library.get("curves") or {}
    curve = curves.get(name) or curves.get("Flat") or {}
    if curve.get("points"):
        return curve["points"]
    if curve.get("control_points"):
        return [
            {"frequency": point["freq"], "gain_db": point["db"]}
            for point in curve["control_points"]
        ]
    frequencies, values = curve.get("freqs") or [], curve.get("values_db") or []
    return [
        {"frequency": frequency, "gain_db": gain}
        for frequency, gain in zip(frequencies, values)
    ]


def render_side(profile_dir, side, house_file):
    settings = _settings(profile_dir)
    measurement = load_measurement(profile_dir / f"measurement-{side}.npz")
    result = render_filter(measurement, settings, _house_points(profile_dir, house_file))
    save_filter_files(profile_dir / f"impulse-{side}", settings.sample_rate, result)
    save_matched_passthrough_files(
        profile_dir / f"passthrough-{side}", settings.sample_rate, settings.ir_length,
        result["bypass_reference_gain_db"],
    )
    save_analysis_json(profile_dir / f"analysis-{side}.json", result)
    save_analysis_plot(profile_dir / f"analysis-{side}.png", result, side.capitalize())
    return result


def render_pair(profile_dir, house_file):
    settings = _settings(profile_dir)
    measurements = {
        side: load_measurement(profile_dir / f"measurement-{side}.npz")
        for side in ("left", "right")
    }
    results = render_filter_pair(measurements, settings, _house_points(profile_dir, house_file))
    for side, result in results.items():
        save_filter_files(profile_dir / f"impulse-{side}", settings.sample_rate, result)
        save_matched_passthrough_files(
            profile_dir / f"passthrough-{side}", settings.sample_rate, settings.ir_length,
            result["bypass_reference_gain_db"],
        )
        save_analysis_json(profile_dir / f"analysis-{side}.json", result)
        save_analysis_plot(profile_dir / f"analysis-{side}.png", result, side.capitalize())
    return results


def analyse_command(args):
    profile_dir = Path(args.profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)
    settings = _settings(profile_dir)
    reference_rate, reference = load_mono_wav(args.reference)
    if reference_rate != settings.sample_rate:
        raise ValueError(f"reference is {reference_rate} Hz; expected {settings.sample_rate} Hz")
    recordings = []
    for path in args.recordings:
        rate, recording = load_mono_wav(path)
        if rate != settings.sample_rate:
            raise ValueError(f"{path} is {rate} Hz; expected {settings.sample_rate} Hz")
        recordings.append(recording)
    measurement = analyse_measurements(
        reference, recordings, settings, _profile(profile_dir).get("microphone_calibration")
    )
    save_measurement(profile_dir / f"measurement-{args.side}.npz", measurement)
    other_side = "right" if args.side == "left" else "left"
    if (profile_dir / f"measurement-{other_side}.npz").exists():
        result = render_pair(profile_dir, Path(args.house_file))[args.side]
    else:
        result = render_side(profile_dir, args.side, Path(args.house_file))
    print(json.dumps({
        "side": args.side,
        "recordings": len(recordings),
        "delays_samples": measurement["delays_samples"].tolist(),
        "correlation_scores": measurement["correlation_scores"].round(4).tolist(),
        "residual_rms_db": round(float(result["residual_rms_db"]), 3),
    }))


def render_command(args):
    profile_dir = Path(args.profile_dir)
    summary = {}
    results = render_pair(profile_dir, Path(args.house_file))
    for side, result in results.items():
        summary[side] = {
            "residual_rms_db": round(float(result["residual_rms_db"]), 3),
            "bypass_reference_gain_db": round(float(result["bypass_reference_gain_db"]), 3),
            "measurement_level_offset_db": round(float(result["measurement_level_offset_db"]), 3),
            "headroom_scale_db": round(float(result["headroom_scale_db"]), 3),
        }
    print(json.dumps(summary))


def build_parser():
    parser = argparse.ArgumentParser(description="Room-correction measurement and FIR renderer")
    commands = parser.add_subparsers(dest="command", required=True)
    analyse = commands.add_parser("analyse", help="analyse one speaker's recordings")
    analyse.add_argument("--profile-dir", required=True)
    analyse.add_argument("--side", choices=("left", "right"), required=True)
    analyse.add_argument("--reference", required=True)
    analyse.add_argument("--house-file", required=True)
    analyse.add_argument("recordings", nargs="+")
    analyse.set_defaults(run=analyse_command)
    render = commands.add_parser("render", help="render both FIRs from stored measurements")
    render.add_argument("--profile-dir", required=True)
    render.add_argument("--house-file", required=True)
    render.set_defaults(run=render_command)
    return parser


def main():
    args = build_parser().parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
