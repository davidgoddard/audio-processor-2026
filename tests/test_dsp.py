import tempfile
import unittest
from pathlib import Path

import numpy as np
from scipy import signal

from room_correction.dsp import (
    CorrectionSettings, analyse_measurements, estimate_delay,
    minimum_phase_spectrum, render_filter, render_filter_pair,
    save_matched_passthrough_files,
)


class DspTests(unittest.TestCase):
    def test_delay_is_removed_not_doubled(self):
        fs = 44100
        t = np.arange(fs) / fs
        reference = signal.chirp(t, 30, 1, 18000, method="logarithmic")
        recording = np.pad(reference, (1379, 2205))
        lag, score = estimate_delay(reference, recording, fs)
        self.assertEqual(lag, 1379)
        self.assertGreater(score, .99)

    def test_real_cepstrum_preserves_requested_magnitude(self):
        bins = 8193
        frequency = np.linspace(0, 1, bins)
        magnitude = 10 ** ((6 * np.sin(7 * frequency) - 3 * frequency) / 20)
        spectrum = minimum_phase_spectrum(magnitude)
        np.testing.assert_allclose(np.abs(spectrum), magnitude, rtol=1e-9, atol=1e-10)
        impulse = np.fft.irfft(spectrum)
        self.assertLess(np.argmax(np.abs(impulse)), len(impulse) // 8)

    def test_actual_truncated_filter_is_close_to_target(self):
        settings = CorrectionSettings()
        fft_length = 65536
        frequencies = np.fft.rfftfreq(fft_length, 1 / settings.sample_rate)
        measured = 5 * np.sin(np.log2(np.maximum(frequencies, 20) / 100) * 1.7)
        measurement = {"frequencies": frequencies, "measured_db": measured}
        result = render_filter(measurement, settings)
        self.assertLess(result["residual_rms_db"], .75)
        self.assertEqual(len(result["impulse"]), settings.ir_length)

    def test_regularized_measurement_recovers_known_response(self):
        settings = CorrectionSettings(response_tail_seconds=.1)
        fs = settings.sample_rate
        duration = 2
        time = np.arange(fs * duration) / fs
        reference = signal.chirp(time, 25, duration, 18000, method="logarithmic")
        room = signal.firwin(129, 6000, fs=fs)
        recording = np.pad(signal.fftconvolve(reference, room), (901, 500))
        measurement = analyse_measurements(reference, [recording], settings)
        self.assertAlmostEqual(int(measurement["delays_samples"][0]), 965, delta=3)
        self.assertTrue(np.all(np.isfinite(measurement["measured_db"])))
        self.assertIn("reference_level_db", measurement)

    def test_stereo_pair_preserves_level_difference_and_shares_headroom(self):
        settings = CorrectionSettings(output_headroom_db=3)
        fft_length = 65536
        frequencies = np.fft.rfftfreq(fft_length, 1 / settings.sample_rate)
        flat = np.zeros_like(frequencies)
        measurements = {
            "left": {
                "frequencies": frequencies,
                "measured_db": flat,
                "reference_level_db": np.asarray(-43.0),
            },
            "right": {
                "frequencies": frequencies,
                "measured_db": flat,
                "reference_level_db": np.asarray(-37.0),
            },
        }
        results = render_filter_pair(measurements, settings)
        left, right = results["left"], results["right"]
        self.assertAlmostEqual(left["headroom_scale_db"], right["headroom_scale_db"], places=9)
        self.assertAlmostEqual(left["measurement_level_offset_db"], -3.0, places=9)
        self.assertAlmostEqual(right["measurement_level_offset_db"], 3.0, places=9)
        self.assertAlmostEqual(
            right["bypass_reference_gain_db"] - left["bypass_reference_gain_db"],
            -6.0, delta=.05,
        )
        self.assertAlmostEqual(
            np.median(right["predicted_db"]) - np.median(left["predicted_db"]),
            0.0, delta=.05,
        )

    def test_negative_headroom_allows_bounded_overload(self):
        settings = CorrectionSettings(output_headroom_db=-12)
        fft_length = 65536
        frequencies = np.fft.rfftfreq(fft_length, 1 / settings.sample_rate)
        result = render_filter(
            {"frequencies": frequencies, "measured_db": np.zeros_like(frequencies)},
            settings,
            [{"frequency": 20, "gain_db": 0}, {"frequency": 100, "gain_db": 20},
             {"frequency": 20000, "gain_db": 0}],
        )
        spectrum = np.fft.rfft(result["impulse"], fft_length)
        audible = (frequencies >= 20) & (frequencies <= 20000)
        peak_db = 20 * np.log10(np.max(np.abs(spectrum[audible])))
        self.assertAlmostEqual(peak_db, 12.0, delta=0.01)

    def test_output_headroom_is_bounded_by_brutefir_safety_policy(self):
        with self.assertRaisesRegex(ValueError, "output_headroom_db"):
            CorrectionSettings(output_headroom_db=-20.1).validate()

    def test_matched_passthrough_is_a_scaled_dirac(self):
        with tempfile.TemporaryDirectory() as directory:
            prefix = Path(directory) / "passthrough-left"
            gain = save_matched_passthrough_files(prefix, 44100, 4096, -12.0)
            raw = np.fromfile(prefix.with_suffix(".raw"), dtype="<i4").astype(float) / (2**31 - 1)
            self.assertEqual(len(raw), 4096)
            self.assertAlmostEqual(gain, 10 ** (-12 / 20), places=12)
            self.assertAlmostEqual(raw[0], gain, places=8)
            np.testing.assert_array_equal(raw[1:], 0)


if __name__ == "__main__":
    unittest.main()
