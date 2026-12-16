# Room Correction Controller

This Raspberry Pi application measures a stereo sound system with a known
logarithmic chirp, estimates the repeatable room/loudspeaker magnitude response,
creates independent left and right correction FIRs, combines them with a named
listening-preference or “house” curve, and loads the final filters into
CamillaDSP. It also manages several competing audio sources: USB analogue input,
AirPlay, UPnP/MPD, and internet radio.

This document is both:

1. a guide to the acoustic/DSP method; and
2. a guide to this implementation and the Pi on which it runs.

## Features

- Browser-driven stereo room measurement using a known logarithmic sweep.
- Robust response estimation across multiple microphone positions.
- Bounded, smoothed, minimum-phase FIR generation for CamillaDSP.
- Named house curves and level-matched correction/pass-through comparison.
- Source arbitration for USB audio, AirPlay, UPnP/MPD, and internet radio.
- Reproducible analysis plots plus synthetic DSP tests.

## Quick start

The application is intended to run on a Raspberry Pi with the ALSA devices,
CamillaDSP configuration, and source services described below. Clone it into the
path expected by the supplied service examples, install the dependencies, and
create the device-local configuration:

```bash
git clone https://github.com/davidgoddard/audio-processor.git /home/pi/app
cd /home/pi/app
cp app.config.example.json app.config.json
python3 -m pip install -r requirements.txt
npm install --omit=dev
npm start
```

Open `http://<pi-hostname>:3000/`. Before making a measurement, adapt
`app.config.json` to the Pi's ALSA devices, mixer control, CamillaDSP devices,
and systemd service name. Runtime measurements, active filters, and
device-local state are deliberately excluded from Git.

## Contents

- [Features](#features)
- [Quick start](#quick-start)
- [System architecture](#system-architecture)
- [What room correction can correct](#what-room-correction-can-correct)
- [Making useful measurements](#making-useful-measurements)
- [DSP algorithm in detail](#dsp-algorithm-in-detail)
- [House curves and filter regeneration](#house-curves-and-filter-regeneration)
- [Worked example](#worked-example)
- [CamillaDSP output and verification](#camilladsp-output-and-verification)
- [Web workflow](#web-workflow)
- [Configuration reference](#configuration-reference)
- [Code and profile layout](#code-and-profile-layout)
- [Command-line use](#command-line-use)
- [Installation and service operation](#installation-and-service-operation)
- [Testing](#testing)
- [Troubleshooting](#troubleshooting)
- [Limits and possible extensions](#limits-and-possible-extensions)

## System architecture

### The common corrected audio path

All normal sources feed the ALSA device `streamer_out`. CamillaDSP reads its
corresponding loopback capture device, applies the currently selected FIR to
each channel, and writes to the physical USB DAC. Its rate-adjust controller
keeps the DAC buffer near a fixed target so independent clocks cannot
accumulate delay.

```mermaid
flowchart LR
    USB[USB CODEC analogue input] --> AF[adc-forwarder / alsaloop]
    AIR[Apple AirPlay / Shairport Sync] --> SO[ALSA streamer_out]
    MPD[UPnP / MPD] --> SO
    RADIO[Internet radio / mpv] --> SO
    AF --> SO
    SO --> CD[CamillaDSP + clock-rate control]
    CD -->|left FIR| L[DAC left]
    CD -->|right FIR| R[DAC right]
    L --> LS[Left speaker]
    R --> RS[Right speaker]
```

The two CamillaDSP modes use the same route:

- **Current correction:** uses the active profile's left and right correction WAVs.
- **Pass-through (level matched):** uses the active profile's left and right
  pass-through WAVs. Each is a per-profile scaled Dirac pulse:
  it applies no equalization, but matches the corresponding correction FIR's
  reference-band gain.

The web app atomically writes and validates a complete CamillaDSP configuration,
then reloads it with SIGHUP. The process remains running and the ALSA route,
latency, rate adjustment, and gain structure remain shared for a meaningful A/B
comparison.

### Source priority and USB-input fallback

The physical USB CODEC input is the idle/default source. The systemd service
`adc-forwarder.service` runs `alsaloop`:

```text
plughw:CARD=CODEC,DEV=0 -> streamer_out
```

Other sources temporarily stop that forwarder so two sources do not write into
the same loopback path:

```mermaid
stateDiagram-v2
    [*] --> USBFallback: system idle
    USBFallback: adc-forwarder active
    USBFallback --> AirPlay: Shairport enters active state
    AirPlay --> USBFallback: Shairport session ends
    USBFallback --> MPD: mpd-router sees MPD playing
    MPD --> USBFallback: MPD paused or stopped
    USBFallback --> Radio: web radio request
    AirPlay --> Radio: web radio request
    MPD --> Radio: web radio request
    Radio --> USBFallback: radio stopped
```

The installed arbitration is split across these components:

| Component | Behaviour |
|---|---|
| `adc-forwarder.service` | Default USB CODEC capture to `streamer_out`, with `alsaloop` drift compensation |
| Shairport `sessioncontrol` hooks | Stop `adc-forwarder` when AirPlay becomes active; restart it after AirPlay exits |
| `mpd-router.service` | Watch MPD state with `mpc`; stop the forwarder while playing and restart it when paused/stopped |
| Web radio controller | Stop MPD, UPnP, Shairport, `mpd-router`, and `adc-forwarder`; let `mpv` own `streamer_out`; restore services afterward |
| Measurement controller | Suspend every competing source and the USB forwarder while chirps are captured |

The relevant installed files are outside this repository:

```text
/etc/systemd/system/adc-forwarder.service
/etc/systemd/system/camilladsp.service
/etc/systemd/system/mpd-router.service
/etc/shairport-sync.conf
/usr/local/bin/mpd-router.sh
/home/pi/camilladsp/config.json
```

AirPlay and MPD have independent event hooks; normal operation assumes the user
starts one intentional network source at a time. Internet radio and measurement
are explicitly exclusive and suspend the other source services.

### Measurement route

Measurements must not include the currently active room correction. The server
therefore plays the reference through `outputdac_direct`, one speaker at a
time, while recording the microphone directly.

```mermaid
flowchart LR
    C[chirp_8s_log.wav] --> D[outputdac_direct]
    D --> S[Left or right speaker]
    S --> RM[Room + microphone]
    RM --> W[recording WAV]
    W --> A[Processor]
    C --> A
    A --> M[Stored measured response]
```

## What room correction can correct

Room correction is effective for repeatable, reasonably broad magnitude
errors, including:

- loudspeaker tonal balance;
- broad room-mode peaks;
- boundary reinforcement;
- persistent bass/treble roll-off within safe boost limits;
- left/right response differences.

It cannot reliably repair every line in a microphone trace:

- A deep cancellation null is caused by out-of-phase arrivals. More electrical
  power normally consumes headroom without filling it.
- Late reverberation cannot be removed throughout a room by one loudspeaker
  filter.
- A complex phase inverse valid at one point can be wrong a few centimetres
  away.
- DSP cannot fix clipping, driver distortion, rattles, background noise, or a
  poor microphone calibration.

This implementation therefore corrects the repeatable **magnitude response**,
not the complete complex room response. It median-combines microphone
positions, smooths in fractional octaves, limits boost/cut, and renders a
causal minimum-phase FIR.

Speaker/listener placement and acoustic treatment remain the preferred fixes
for severe nulls and long decay.

## Making useful measurements

### Reference sweep

`chirp_8s_log.wav` is the exact reference used by the server and processor:

- mono;
- 44.1 kHz;
- eight seconds;
- signed 32-bit PCM;
- logarithmic sweep through the audible band.

A logarithmic sweep spends comparable time in every octave. This is well suited
to audio systems, whose behaviour and perception are naturally described in
octaves.

Changing the reference invalidates existing recordings. Analysis must use the
same digital WAV that was played.

### Microphone positions

For one listening seat:

1. Put the microphone at ear height.
2. Orient it according to its calibration instructions.
3. Record at least three positions around the listener's head region.
4. Move roughly 15–30 cm between positions.

For a sofa or listening zone, use five to nine positions distributed across
the useful area. Do not include unrelated parts of the room simply to increase
the count.

The processor takes the median magnitude at each frequency. A feature shared
across positions survives; a narrow position-specific anomaly is rejected.

### Measurement level

- Make the sweep comfortably louder than ambient noise.
- Do not clip the DAC, amplifier, speaker, microphone, or ADC.
- Keep microphone gain constant within one named profile.
- Stop people, fans, and unrelated playback during a sweep.
- Do not demand deep bass from a speaker that cannot reproduce it safely.

The common absolute microphone level is removed by the processor, but the
left/right level difference within a named profile is retained. Keep
microphone gain, distance and recording controls unchanged between the two
speakers; otherwise that difference cannot represent speaker balance.

### Real input example

This figure was generated from the retained Lounge left-channel reference and
first microphone recording. The dashed line is the detected sweep start.

![Reference chirp, microphone recording, and spectrogram](docs/images/measurement-input.png)

The correlation score is not expected to approach one: the recording includes
speaker/room response, noise, silence, and a different overall level. What
matters is a strong, unambiguous peak at the correct sweep position.

Regenerate every documentation figure on the Pi with:

```bash
cd /home/pi/app
python3 scripts/generate_readme_figures.py --profile Lounge --side left
```

## DSP algorithm in detail

The implementation is in `room_correction/dsp.py`. `processor.py` invokes the
profile-oriented CLI in `room_correction/cli.py`.

Notation:

- `x[n]`: known reference sweep;
- `y[n]`: microphone recording;
- `X[k]`, `Y[k]`: their discrete Fourier transforms;
- `H[k]`: estimated speaker/room/microphone transfer function;
- `C[k]`: correction filter response;
- `f[k]`: frequency at bin `k`.

### 1. Read and validate audio

Integer PCM is converted to floating point close to `[-1, 1]`. Unsigned data
is centred around its numeric midpoint. Stereo data is averaged to mono,
although web recordings are mono. Empty and non-finite signals are rejected.

Reference and recordings must have the configured sample rate. The CLI rejects
a mismatch rather than silently resampling.

### 2. Locate the sweep and remove latency

The reference and recording are filtered with a fourth-order Butterworth
band-pass implemented as second-order sections. Each is normalized by its
Euclidean norm:

```math
\hat{x}[n] = \frac{x_f[n]}{\lVert x_f\rVert_2+\epsilon},\qquad
\hat{y}[n] = \frac{y_f[n]}{\lVert y_f\rVert_2+\epsilon}
```

Full FFT correlation is calculated:

```math
r_{yx}[\ell] = \sum_n \hat{y}[n]\hat{x}[n-\ell]
```

The sweep delay is:

```math
\ell_{start}=\operatorname*{arg\,max}_{\ell}r_{yx}[\ell]
```

A positive delay means that the sweep starts later in the recording. Those
leading samples are removed. The implementation does not mistakenly add the
delay a second time.

The aligned segment includes the reference duration plus
`response_tail_seconds` so the response immediately following the digital
sweep is retained.

### 3. Zero padding and FFT size

Reference and aligned recording use the same segment length and are padded to
the next power of two:

```math
N_{FFT}=2^{\lceil\log_2(N_{segment})\rceil}
```

Padding does not add measurement information; it provides an efficient shared
FFT grid.

### 4. Regularized transfer estimate

Simple division `Y/X` becomes unstable where the reference has little energy.
The code uses a Tikhonov/Wiener-style regularized inverse:

```math
H[k]=\frac{Y[k]X^*[k]}{|X[k]|^2+\lambda}
```

Regularization is relative to maximum reference power:

```math
\lambda=\max_k|X[k]|^2\,10^{R_{dB}/10}
```

`R_dB` is `regularization_db`, default `-80 dB`. It has little effect where the
sweep is strong and prevents excessive division where source energy approaches
zero.

Only magnitude is retained:

```math
H_{dB}[k]=20\log_{10}(\max(|H[k]|,\epsilon))
```

This is a deliberate magnitude-EQ design, not a full room-phase inverse.

### 5. Combine positions

For `M` recordings:

```math
H_{median,dB}[k]=\operatorname{median}_{m=1\ldots M}H_{m,dB}[k]
```

Median magnitude is used instead of waveform averaging. Waveform phase changes
rapidly with centimetre-scale microphone movement and can create artificial
cancellations when averaged directly.

### 6. Optional microphone calibration

A profile can set `microphone_calibration` to a text file containing frequency
and microphone response in dB. Lines beginning with `#`, `*`, or `;` are
comments. At least two positive-frequency rows are required.

The calibration is interpolated in log-frequency and subtracted:

```math
H_{calibrated,dB}(f)=H_{measured,dB}(f)-M_{cal,dB}(f)
```

Use the calibration supplied for the actual microphone or serial number.

### 7. Fractional-octave smoothing

Dense comb filtering changes with listening position and should not be
electrically inverted. The response is averaged in dB in a window centred in
`log2(f)`.

For `smoothing_fraction=q`, the full width is `1/q` octave:

```math
\log_2f'\in\left[\log_2f-\frac{1}{2q},\log_2f+\frac{1}{2q}\right]
```

| Setting | Window | Use |
|---:|---:|---|
| 3 | 1/3 octave | broad, robust, multi-seat correction |
| 6 | 1/6 octave | default balance of detail and stability |
| 12 | 1/12 octave | detailed single-seat correction |
| 24+ | very narrow | diagnostic; easy to overfit |

Larger denominators mean narrower windows and therefore **less** smoothing.

### 8. Separate common measurement level from stereo balance

For each speaker, the processor interpolates the response onto 2,048
log-spaced frequencies between the correction limits and finds its median
level `L_s`:

```math
L_s=\operatorname{median}_{f\in[f_L,f_H]}H_{smooth,s,dB}(f)
```

The stored response shape has `L_s` subtracted, but `L_s` itself is also saved.
During a stereo render, the common level `(L_left+L_right)/2` is discarded and
each channel's offset from that common level is restored. This removes
microphone preamp gain and measurement distance while preserving measured
speaker balance. Log-spaced sampling prevents the many high-frequency linear
FFT bins from dominating the reference level.

Older measurement files without the saved scalar still render safely, but
must be re-analysed from their retained recordings before acoustic left/right
level can be recovered.

### 9. Form a bounded room inverse

For a flat base target:

```math
C_{raw,s,dB}(f)=-sH_{relative+balance,s,dB}(f)
```

where `s` is correction `strength`. The default `1.0` asks for full inversion
of the smoothed magnitude.

The room correction is clipped asymmetrically:

```math
C_{room,dB}(f)=\operatorname{clip}
\left(C_{raw,dB}(f),-C_{max},+B_{max}\right)
```

Defaults are 18 dB maximum cut and 9 dB maximum boost. Removing energy is
usually safer than adding it. Boost cannot repair a geometric cancellation and
costs amplifier/driver headroom.

### 10. Correction-band taper

Correction is fully active from `correction_low_hz` to
`correction_high_hz`. A raised-cosine weight transitions toward zero correction
outside that range over `transition_octaves`:

```math
C_{weighted,dB}(f)=w(f)C_{room,dB}(f)
```

This returns to unity outside the controlled region. It is not a brick-wall
band-pass that silences out-of-band audio.

### 11. Add the selected target/house curve

House-curve points are interpolated in log-frequency and receive the same edge
taper. The requested final filter shape is:

```math
C_{total,dB}(f)=C_{room,dB}(f)+T_{house,dB}(f)
```

This is the practical form of “preferred target minus measured response”, with
the room portion subject to strength and safety limits.

### 12. Real-cepstrum minimum phase

The requested curve defines magnitude, not phase. The processor constructs a
causal minimum-phase response with a real cepstrum.

Convert to linear magnitude and log magnitude:

```math
A[k]=10^{C_{total,dB}[k]/20},\qquad
L[k]=\log(\max(A[k],\epsilon))
```

An even two-sided `L[k]` is inverse-transformed to a real cepstrum `c[n]`.
Create the minimum-phase cepstrum:

```math
c_{min}[n]=
\begin{cases}
c[0] & n=0\\
2c[n] & 1\le n<N/2\\
c[N/2] & n=N/2\\
0 & n>N/2
\end{cases}
```

Then:

```math
C_{min}[k]=\exp\left(FFT\{c_{min}[n]\}\right)
```

This preserves magnitude and places energy near the start of the impulse. It
avoids applying a Hilbert transform to only a one-sided spectrum or using the
wrong phase sign, either of which can put corrective energy at the end of a
long FFT and lose it during truncation.

### 13. Produce a finite causal FIR

The design FFT is at least 16,384 points and normally eight times the FIR
length. After inverse FFT, the first `ir_length` samples are retained. The final
12.5% receives a cosine taper to avoid an abrupt endpoint.

At the defaults:

```text
4096 / 44100 = 92.88 ms
```

This provides useful control near 30 Hz while remaining inexpensive for
CamillaDSP.

### 14. Apply shared stereo output headroom

Both truncated FIRs are FFT-measured first. The largest magnitude found in
either channel from 20 Hz to the audible upper bound sets one shared scale:

```math
\max_{s\in\{L,R\},f\in audible}|C_{actual,s}(f)|=10^{-H_{headroom,dB}/20}
```

With the default `output_headroom_db=-12`, the FIR is allowed to reach `+12 dB`
so large positive house targets do not lower the rest of the signal as much.
This deliberately accepts possible output clipping. CamillaDSP performs the
convolution in floating point, but samples outside full scale clip when they
are converted for the S16 DAC. Use a non-negative value when peak-safe output
is required. The exact same scalar is applied to both
channels: a large correction peak on one side can no longer shift the stereo
image by attenuating only that FIR. Frequency-specific left/right corrections
remain independent.

The room boost limit is applied before the house curve is added, so their
combined peak can be larger than `max_boost_db`.

Gain safety is a frequency-domain property; normalizing the largest impulse
coefficient to one does not guarantee safe convolution gain.

### 15. Build a level-matched pass-through

Peak-safe correction can be much quieter than a unity Dirac. Boosting the
correction to match unity would undo its headroom and can clip. Instead, the
renderer measures each final FIR's median absolute gain on a logarithmic grid
from 500 Hz to 2 kHz:

```math
G_{ref,s}=median_{f\in[500,2000]}\left(20\log_{10}|C_s(f)|\right)
```

It then writes a channel-specific scaled Dirac:

```math
p_s[0]=10^{G_{ref,s}/20},\qquad p_s[n>0]=0
```

`passthrough-left.raw` and `passthrough-right.raw` therefore have flat
frequency response and exactly one non-zero coefficient. They reproduce the
safe correction's reference-band level without reproducing its equalization.
They are regenerated whenever the correction or house curve is rendered. Any
measured acoustic balance compensation included in the correction pair is
therefore also present during the A/B pass-through comparison.

This is reference-band matching, not a promise that every recording has
identical perceived loudness: a large bass target can still change subjective
loudness. It removes the otherwise misleading constant gain jump while keeping
the comparison unclipped.

### 16. Verify the exact saved FIR

The saved, truncated, tapered, scaled FIR is transformed back to frequency.
Analysis uses this actual result rather than the unattainable pre-truncation
design.

Headroom is a constant offset, so the actual correction is median-aligned to
the requested curve for shape comparison. Prediction is:

```math
P_{s,dB}(f)=H_{relative+balance,s,dB}(f)+C_{actual,shape,s,dB}(f)
```

The verification image displays measured response, target, predicted response,
requested filter, actual finite FIR, and the absolute A/B reference gain used
to build the matched Dirac.

## House curves and filter regeneration

### The room analysis is not overwritten

The canonical analysed room data is stored independently:

```text
measurement-left.npz
measurement-right.npz
```

These files contain the frequency grid, measured response, retained measurement
reference level, alignment delays, and correlation diagnostics. They are the
reusable result of chirp alignment, deconvolution, multi-position combination,
calibration, smoothing, and level separation.

The selected house curve does **not** modify these measurement files and is not
destructively convolved onto them.

### Why switching a curve regenerates the final FIR

There is one final playback FIR per side for the selected profile/curve.
When a curve changes, the application regenerates that final 4,096-tap FIR from
the stored measurement:

```mermaid
flowchart LR
    M[Stored measurement NPZ] --> I[Bounded room inverse]
    H[New house curve] --> T[New total target]
    I --> T
    T --> P[Minimum-phase + truncate + headroom]
    P --> R[New final WAV + RAW]
```

So, technically, the complete **final FIR** is rendered again. However:

- no chirp is replayed;
- no WAV recording is re-read or aligned;
- no transfer function is re-estimated;
- no previous rendered FIR is used as the source;
- curves never accumulate on top of one another;
- the room analysis remains unchanged and reusable.

Re-rendering the whole FIR is intentional. Minimum-phase phase, finite-length
truncation, taper, and safe headroom depend on the combined target. Multiplying
a zero-phase house magnitude onto an already truncated FIR and truncating again
can create non-causal wraparound and lose part of the requested curve.

The current implementation renders in seconds and then requires profile
activation to copy the new WAV files to the live CamillaDSP paths. A future cache
could pre-render `profile × house-curve` combinations for instant switching,
but those cached RAW files would still be derived independently from the same
stored measurement.

### Curve format and practice

`house_curves.json` stores reusable named log-frequency control points:

```json
{
  "version": 3,
  "curves": {
    "Flat": {
      "points": [
        { "frequency": 20, "gain_db": 0 },
        { "frequency": 20000, "gain_db": 0 }
      ]
    }
  }
}
```

There is no universal curve for a musical genre. `Classical` and `Spoken Word`
are convenient listening presets, not standards. Start with small ±1–3 dB
changes. Large positive regions consume headroom. Legacy experimental curves
are preserved and may be intentionally extreme.

## Worked example

This example uses the three retained Lounge left-channel measurements with the
Flat target.

![Measured response, target, predicted result, and actual FIR verification](docs/images/correction-result.png)

The upper plot shows:

- blue: median, smoothed, normalized system response;
- orange: selected target;
- green: prediction using the exact saved FIR.

The lower plot compares the requested correction with the exact finite FIR.
Their residual in this example is about 0.16 dB RMS. Where the prediction does
not reach the target, boost/cut clamps or correction-band taper are normally
responsible.

The actual FIR is shown below:

![Causal FIR waveform, cumulative energy, and exact FFT](docs/images/fir-output.png)

Most energy is near time zero because this is a minimum-phase equalizer. It is
not the measured acoustic impulse response, which would include propagation
delay and long reflections.

## CamillaDSP output and verification

Each profile contains:

- `impulse-left.wav`, `impulse-right.wav`: floating-point inspection files;
- `impulse-left.raw`, `impulse-right.raw`: legacy signed 32-bit renderings;
- `passthrough-left.wav/raw`, `passthrough-right.wav/raw`: level-matched scaled
  Dirac coefficients for transparent A/B comparison;
- `analysis-left/right.png`: verified result plots;
- `analysis-left/right.json`: downsampled plot data and
  `bypass_reference_gain_db`;
- `measurement-left/right.npz`: reusable analysed room data.

The WAV files are the active CamillaDSP coefficients. RAW describes a
headerless stream of integer FIR coefficients retained as a render artifact.
The RAW and WAV files are both final playback filters containing the bounded room
correction plus the currently selected house curve. The independent,
house-curve-free room analysis is the pair of `measurement-*.npz` files.

RAW quantization is:

```math
q[n]=clip\left(round(h[n](2^{31}-1)),-2^{31},2^{31}-1\right)
```

and is written explicitly as little-endian `int32`.

Activating a profile:

1. copies its two correction and two matched-pass-through WAV files to the live
   paths;
2. updates `currentProfile.json`;
3. writes and validates `/home/pi/camilladsp/config.json`;
4. restarts CamillaDSP and waits for the service to become active;
5. selects correction mode.

## Web workflow

Open:

```text
http://lounge.local:3000/
```

### Create and measure

1. Create or select a named location/sound-system profile.
2. Open **Hardware** and verify capture device, direct playback device, mixer
   card, and control.
3. Place the microphone.
4. Select **Record L + R** and do not move it between that pair.
5. Move the microphone and add at least two more pairs.

### Analyse

1. Choose strength, smoothing, limits, and maximum boost/cut.
2. Save settings.
3. Select **Analyse and build filters**.
4. Inspect both verification plots.

### Apply a curve

1. Select or create a named curve.
2. Click near an existing point to select it; the editor uses a screen-space
   snap radius so a near miss does not create a duplicate. Click elsewhere to
   add a point and drag points to shape the curve. Double-click or right-click
   a point to remove it. **Undo** reverses additions, removals, drags, and exact
   value edits from the current editing session. The horizontal axis is
   logarithmic, matching the DSP interpolation.
3. For precise entry, open **Exact values…**. This table is an alternative view
   of the same points, not a separate curve.
4. Select **Save curve**, then **Apply**. This renders new final FIRs from stored
   NPZ data, makes this the active sound-system profile, restarts CamillaDSP, and
   selects correction mode.
5. Inspect the plots.

To change sound systems without changing its assigned curve, select the named
sound system at the top of the page and select **Activate**. This copies that
profile's existing filters into the live CamillaDSP locations and selects
correction mode.

### A/B comparison

Use **Current correction** and **Pass-through (level matched)**. The app reloads
CamillaDSP with either the correction FIRs or the matched Dirac coefficients,
so the route and reference-band gain remain comparable. Listen for tonal balance,
clarity, imaging, and bass behaviour rather than a simple volume advantage.

### Internet radio

Open:

```text
http://lounge.local:3000/radio
```

Starting radio suspends USB fallback, AirPlay, MPD/UPnP, and the MPD router.
`mpv` writes to `streamer_out`, so correction/pass-through still applies.
Stopping radio restores those services in reverse order, ending with the
normal USB-input fallback available again. Volume changes use mpv IPC without
restarting the stream.

Play, Stop, and volume actions are serialized server-side so repeated clicks
cannot spawn competing players. The player writes a PID file and a dedicated
JSON IPC socket under `/tmp`; status can rediscover an existing player, and
Stop uses the tracked child, IPC socket, and PID fallbacks before restoring
source services. The radio page also disables Play and Stop while an action is
in progress.

## Configuration reference

Hardware/runtime settings live in `app.config.json`; a template is in
`app.config.example.json`.

### Recording and runtime

| Setting | Meaning |
|---|---|
| `port` | Web port; `PORT` environment variable overrides it |
| `sample_rate` | Server capture/playback rate |
| `reference_wav` | Exact reference played and analysed |
| `recording.capture_device` | ALSA microphone/ADC capture device |
| `recording.playback_device` | Direct uncorrected measurement output |
| `recording.pre_roll_seconds` | Capture time before sweep playback |
| `recording.post_roll_seconds` | Capture time after sweep |
| `recording.mixer_card` | Mixer card for L/R selection |
| `recording.mixer_control` | Mixer control for L/R selection |
| `recording.measurement_level_percent` | Sweep playback mixer level |

Stable ALSA names are preferable to numeric card indexes:

```json
{
  "capture_device": "hw:CARD=CODEC,DEV=0",
  "playback_device": "outputdac_direct",
  "mixer_card": "CODEC",
  "mixer_control": "PCM"
}
```

### Per-profile correction settings

| Setting | Default | Meaning |
|---|---:|---|
| `sample_rate` | 44100 | DSP/output rate |
| `ir_length` | 4096 | Power-of-two FIR length |
| `correction_low_hz` | 30 | Full correction lower bound |
| `correction_high_hz` | 16000 | Full correction upper bound |
| `smoothing_fraction` | 6 | 1/N-octave denominator |
| `strength` | 1.0 | Fraction of smoothed room error inverted |
| `max_boost_db` | 9 | Maximum room-inverse boost |
| `max_cut_db` | 18 | Maximum room-inverse cut |
| `transition_octaves` | 0.5 | Correction edge taper width |
| `response_tail_seconds` | 0.5 | Tail retained after chirp |
| `regularization_db` | -80 | Inverse regularization relative to peak power |
| `output_headroom_db` | -12 | Final FIR headroom; negative values permit that much overload |
| `bypass_match_low_hz` | 500 | Lower bound of pass-through matching band |
| `bypass_match_high_hz` | 2000 | Upper bound of pass-through matching band |

### Source services

`radio.pause_services_during_measurement` is also the exclusive source-service
set used by radio. On this Pi it contains, in stop order:

```json
[
  "mpd-router",
  "shairport-sync",
  "upmpdcli",
  "mpd",
  "adc-forwarder"
]
```

Services are started in reverse order so the USB fallback is available before
the state watchers and network renderers resume.

### CamillaDSP

CamillaDSP's devices, playback format, chunk size, queue limit, target buffer level, live WAV
paths, configuration path, and service are configured under `camilladsp` in
`app.config.json`.

The production settings use:

| Setting | Live value |
|---|---|
| Capture | `hw:Loopback,1,0`, stereo S32_LE |
| Playback | `hw:CODEC,0,0`, stereo S16_LE |
| Chunk | 512 frames |
| Queue limit | 2 chunks |
| Target level | 1,024 frames |
| Rate adjustment | Enabled using ALSA loopback clock tuning |

The app validates every generated configuration with `camilladsp --check`
before signalling the running process with SIGHUP.

## Code and profile layout

```text
server.js                         Web/API, routing, recording, radio, CamillaDSP
processor.py                      Python CLI entry point
room_correction/
  dsp.py                          DSP algorithms
  cli.py                          Profile-oriented processing
web/
  index.html                      Profiles, measurement, curves, A/B UI
  radio.html                      Radio UI
scripts/
  generate_readme_figures.py      Reproduce documentation figures
  migrate_house_curves.py         Legacy curve conversion
docs/images/                      Reproducible real-data figures
tests/test_dsp.py                 Synthetic numerical tests
app.config.json                   Live hardware/runtime configuration
house_curves.json                 Named curve library
radio-stations.json               Radio station list
chirp_8s_log.wav                  Measurement reference
uploads/<profile>/                Original recordings and generated results
impulse-left.wav                  Active CamillaDSP left filter
impulse-right.wav                 Active CamillaDSP right filter
passthrough-left.wav              Active profile's matched left Dirac
passthrough-right.wav             Active profile's matched right Dirac
currentProfile.json               Active profile name
playback-mode.json                Persisted correction/pass-through selection
```

Typical profile:

```text
uploads/Lounge/
  profile.json
  recording-1_L.wav               legacy names supported
  recording-1_R.wav
  recording-002-left.wav          new naming convention
  recording-002-right.wav
  measurement-left.npz
  measurement-right.npz
  impulse-left.wav
  impulse-left.raw
  impulse-right.wav
  impulse-right.raw
  passthrough-left.wav
  passthrough-left.raw
  passthrough-right.wav
  passthrough-right.raw
  analysis-left.json
  analysis-left.png
  analysis-right.json
  analysis-right.png
```

Original recordings are the irreplaceable evidence. NPZ data, FIRs, and plots
can be regenerated. Back up recordings, profiles, configuration, and curves.

## Command-line use

Analyse one side manually on the Pi:

```bash
cd /home/pi/app
python3 processor.py analyse \
  --profile-dir uploads/Lounge \
  --side left \
  --reference chirp_8s_log.wav \
  --house-file house_curves.json \
  uploads/Lounge/recording-*_L.wav
```

Re-render both final filters after changing only the curve selection:

```bash
python3 processor.py render \
  --profile-dir uploads/Lounge \
  --house-file house_curves.json
```

The render command loads stored `measurement-*.npz`; it does not redo chirp
deconvolution.

## Installation and service operation

Required components:

- Python 3, NumPy, SciPy, Matplotlib;
- Node.js 18+ and Express;
- `arecord`, `aplay`, and `amixer`;
- `mpv`;
- CamillaDSP 4.1 or newer with ALSA and WebSocket support.

Install on the Raspberry Pi, not on a mounted development machine:

```bash
cd /home/pi/app
python3 -m pip install -r requirements.txt
npm install --omit=dev
```

The web unit uses:

```ini
[Service]
User=pi
Group=pi
WorkingDirectory=/home/pi/app
Environment=PORT=3000
ExecStart=/usr/bin/node /home/pi/app/server.js
Restart=always
RestartSec=1
```

Useful commands:

```bash
sudo systemctl restart roomcorr-web
systemctl status roomcorr-web camilladsp adc-forwarder mpd-router
journalctl -u roomcorr-web -n 100 --no-pager
```

## Testing

Run on the Pi so the deployed ARM scientific stack is exercised:

```bash
cd /home/pi/app
python3 -m unittest discover -s tests -v
node --check server.js
```

Tests cover delay estimation, regularized measurement recovery, real-cepstrum
minimum-phase construction, truncated-FIR accuracy, stereo level matching,
headroom policy, and matched pass-through generation.

Validation should exist at several levels:

- synthetic unit tests;
- FFT of the exact saved FIR;
- CamillaDSP configuration validation, load, and A/B checks;
- an independent post-correction microphone sweep;
- listening comparisons at matched perceived loudness.

Prediction proves that the filter matches its stored linear model. It does not
replace an independent acoustic verification measurement.

## Troubleshooting

### Capture device is busy

The USB fallback forwarder may still own the CODEC capture device:

```bash
systemctl status adc-forwarder mpd-router
```

Measurement should suspend both. Check `pause_services_during_measurement` and
web-service logs.

### USB input mixes with radio or a sweep

`adc-forwarder` was not stopped or was restarted early. Check Shairport hooks,
`mpd-router`, and the configured service list. Radio and measurement must have
exclusive source ownership.

### USB input does not return after playback

```bash
sudo systemctl start adc-forwarder
systemctl status adc-forwarder
journalctl -u adc-forwarder -n 100 --no-pager
```

Also check whether MPD still reports `playing` or AirPlay remains active; their
routers intentionally keep the fallback stopped.

### Chirp cannot be located

- Confirm the configured reference is the file actually played.
- Confirm sample rates match.
- Confirm the intended speaker was audible in the microphone WAV.
- Increase signal-to-noise ratio without clipping.
- Inspect the waveform before changing DSP parameters.

### Response is implausibly jagged

- Add microphone positions.
- Increase smoothing by lowering `smoothing_fraction`, e.g. 12 to 6 or 3.
- Check calibration data, clipping, noise, cables, and physical rattles.

### Prediction does not reach target

- Required correction may exceed boost/cut limits.
- Frequency may be in an edge transition.
- House curve may be too aggressive.
- The finite FIR may not represent a sharp low-frequency feature.
- A deep null may be intentionally left unfilled.

Do not automatically raise maximum boost. Try placement or treatment first.

### Requested and actual FIR differ

- Smooth the measurement or curve.
- Remove close, contradictory curve points.
- Avoid abrupt changes at correction limits.
- Increase FIR length only if CamillaDSP latency and CPU load permit it.

The actual FIR trace is authoritative.

### Aggressive curve sounds quiet

Positive target gain can require global attenuation beyond the configured overload allowance. The normal web
pass-through is automatically attenuated to the correction's 500 Hz–2 kHz
reference gain, so A/B should no longer have a large constant volume jump.
Increase normal playback volume cautiously. Do not normalize individual impulse
coefficients to full scale or substitute the unmatched unity `flat` coefficient
for listening comparisons.

### CamillaDSP activation fails after restart

```bash
systemctl status camilladsp
journalctl -u camilladsp -n 100 --no-pager
ss -ltn | grep 1234
```

The server validates `/home/pi/camilladsp/config.json` before reload and waits
for `camilladsp.service` to remain active. Check that all four live WAV files
exist and that the configured ALSA devices are available.

### ALSA indexes change

Use stable names such as `hw:CARD=CODEC,DEV=0` instead of `hw:3,0`.

```bash
aplay -l
arecord -l
amixer -c CODEC scontrols
```

## Limits and possible extensions

Potential future improvements include:

- microphone-calibration upload and validation in the UI;
- preflight clipping/noise-floor checks for every take;
- uncertainty bands across microphone positions;
- a log-frequency/perceptually weighted residual alongside bin-wise RMS;
- subwoofer crossover, polarity, and delay integration;
- automatic independent post-correction verification;
- cached `profile × curve` FIRs for near-instant target switching;
- short-window mixed-phase correction limited to the direct arrival;
- versioned DSP metadata in every profile.

Any extension should preserve three properties:

1. Original recordings remain untouched and reproducible.
2. Every target is rendered from stored measurement state, never from a
   repeatedly processed old RAW filter.
3. Analysis verifies the exact finite FIR sent to CamillaDSP, not merely an ideal
   frequency curve.
