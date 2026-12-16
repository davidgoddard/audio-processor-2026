"use strict";

const express = require("express");
const fs = require("fs/promises");
const fssync = require("fs");
const path = require("path");
const net = require("net");
const crypto = require("crypto");
const { spawn } = require("child_process");

const ROOT = __dirname;
const WEB = path.join(ROOT, "web");
const UPLOADS = path.join(ROOT, "uploads");
const CONFIG_FILE = path.join(ROOT, "app.config.json");
const CONFIG_EXAMPLE = path.join(ROOT, "app.config.example.json");
const ACTIVE_FILE = path.join(ROOT, "currentProfile.json");
const CURVES_FILE = path.join(ROOT, "house_curves.json");
const STATIONS_FILE = path.join(ROOT, "radio-stations.json");
const RADIO_SETTINGS_FILE = path.join(ROOT, "radio-settings.json");
const PLAYBACK_MODE_FILE = path.join(ROOT, "playback-mode.json");
const VOLUME_FILE = path.join(ROOT, "volume.json");
const RADIO_SOCKET = "/tmp/room-correction-radio.sock";
const RADIO_PID_FILE = "/tmp/room-correction-radio.pid";

const DEFAULT_CORRECTION = {
  sample_rate: 44100,
  ir_length: 4096,
  correction_low_hz: 30,
  correction_high_hz: 16000,
  smoothing_fraction: 6,
  strength: 1,
  max_boost_db: 9,
  max_cut_db: 18,
  transition_octaves: 0.5,
  response_tail_seconds: 0.5,
  regularization_db: -80,
  // Negative headroom deliberately permits limited full-scale overload in the
  // rendered FIR. CamillaDSP uses floating-point processing and clips only
  // when converting to the S16 output device, so use this setting cautiously.
  output_headroom_db: -12,
  bypass_match_low_hz: 500,
  bypass_match_high_hz: 2000,
};

let operation = null;
let playbackMode = "correction";
let radioProcess = null;
let radioState = { active: false, station: null, volume: 78, error: null };
let radioOwnsSources = false;
let radioActionQueue = Promise.resolve();

function sleep(ms) { return new Promise(resolve => setTimeout(resolve, ms)); }
function log(...values) { console.log(new Date().toISOString(), ...values); }

function queueRadioAction(task) {
  const action = radioActionQueue.then(task, task);
  radioActionQueue = action.catch(error => log("radio action warning", error.message));
  return action;
}

async function readJson(file, fallback) {
  try { return JSON.parse(await fs.readFile(file, "utf8")); }
  catch (error) { if (error.code === "ENOENT") return fallback; throw error; }
}

async function writeJson(file, value) {
  const temporary = `${file}.tmp`;
  await fs.writeFile(temporary, `${JSON.stringify(value, null, 2)}\n`);
  await fs.rename(temporary, file);
}

function merge(base, override) {
  const output = { ...base };
  for (const [key, value] of Object.entries(override || {})) {
    output[key] = value && typeof value === "object" && !Array.isArray(value)
      ? merge(base[key] || {}, value) : value;
  }
  return output;
}

async function getConfig() {
  const defaults = await readJson(CONFIG_EXAMPLE, {});
  const configured = await readJson(CONFIG_FILE, {});
  return merge(defaults, configured);
}

function run(command, args, options = {}) {
  return new Promise((resolve, reject) => {
    log("run", command, args.join(" "));
    const child = spawn(command, args, { cwd: ROOT, stdio: ["ignore", "pipe", "pipe"], ...options });
    let stdout = "", stderr = "";
    child.stdout?.on("data", chunk => { stdout += chunk; });
    child.stderr?.on("data", chunk => { stderr += chunk; });
    child.once("error", reject);
    child.once("close", code => code === 0
      ? resolve({ stdout: stdout.trim(), stderr: stderr.trim() })
      : reject(new Error(`${command} exited ${code}: ${stderr.trim() || stdout.trim()}`)));
  });
}

function camillaCommand(config, command) {
  return new Promise((resolve, reject) => {
    const payload = Buffer.from(JSON.stringify(command));
    const mask = crypto.randomBytes(4);
    const header = payload.length < 126
      ? Buffer.from([0x81, 0x80 | payload.length])
      : Buffer.from([0x81, 0xfe, payload.length >> 8, payload.length & 0xff]);
    const masked = Buffer.from(payload.map((value, index) => value ^ mask[index % 4]));
    const key = crypto.randomBytes(16).toString("base64");
    const socket = net.createConnection({ host: config.host || "127.0.0.1", port: Number(config.port) });
    let buffer = Buffer.alloc(0), upgraded = false, settled = false;
    const finish = (error, value) => {
      if (settled) return;
      settled = true;
      socket.destroy();
      error ? reject(error) : resolve(value);
    };
    socket.setTimeout(2000, () => finish(new Error("CamillaDSP control timed out")));
    socket.on("error", error => finish(error));
    socket.on("connect", () => socket.write([
      "GET / HTTP/1.1", `Host: ${config.host || "127.0.0.1"}:${config.port}`,
      "Upgrade: websocket", "Connection: Upgrade", `Sec-WebSocket-Key: ${key}`,
      "Sec-WebSocket-Version: 13", "", "",
    ].join("\r\n")));
    socket.on("data", chunk => {
      buffer = Buffer.concat([buffer, chunk]);
      if (!upgraded) {
        const end = buffer.indexOf("\r\n\r\n");
        if (end < 0) return;
        const response = buffer.subarray(0, end).toString("ascii");
        if (!/^HTTP\/1\.1 101\b/.test(response)) return finish(new Error("CamillaDSP rejected WebSocket control"));
        upgraded = true;
        buffer = buffer.subarray(end + 4);
        socket.write(Buffer.concat([header, mask, masked]));
      }
      if (buffer.length < 2) return;
      let length = buffer[1] & 0x7f, offset = 2;
      if (length === 126) {
        if (buffer.length < 4) return;
        length = buffer.readUInt16BE(2); offset = 4;
      }
      if (buffer.length < offset + length) return;
      try { finish(null, JSON.parse(buffer.subarray(offset, offset + length).toString("utf8"))); }
      catch (error) { finish(error); }
    });
  });
}

async function exclusive(label, task) {
  if (operation) throw Object.assign(new Error(`Busy: ${operation}`), { status: 409 });
  operation = label;
  try { return await task(); }
  finally { operation = null; }
}

function safeName(value) {
  const name = String(value || "").trim();
  if (!/^[\w][\w .()-]{0,63}$/u.test(name)) throw Object.assign(new Error("Invalid name"), { status: 400 });
  return name;
}

function validatedCurvePoints(input) {
  if (!Array.isArray(input) || input.length < 2 || input.length > 128) {
    throw Object.assign(new Error("A house curve needs between 2 and 128 points"), { status: 400 });
  }
  const points = input.map(point => ({
    frequency: Number(point?.frequency),
    gain_db: Number(point?.gain_db),
  })).sort((a, b) => a.frequency - b.frequency);
  if (points.some(point => !Number.isFinite(point.frequency) || point.frequency < 20 || point.frequency > 20000)) {
    throw Object.assign(new Error("Curve frequencies must be between 20 Hz and 20 kHz"), { status: 400 });
  }
  if (points.some(point => !Number.isFinite(point.gain_db) || point.gain_db < -30 || point.gain_db > 30)) {
    throw Object.assign(new Error("Curve levels must be between -30 and +30 dB"), { status: 400 });
  }
  if (points.some((point, index) => index > 0 && point.frequency === points[index - 1].frequency)) {
    throw Object.assign(new Error("Curve points must use different frequencies"), { status: 400 });
  }
  return points;
}

function profileDir(name) { return path.join(UPLOADS, safeName(name)); }

async function ensureProfile(name, updates = {}) {
  const dir = profileDir(name);
  await fs.mkdir(dir, { recursive: true });
  const old = await readJson(path.join(dir, "profile.json"), {});
  const curveData = await readJson(CURVES_FILE, { assignments: {} });
  const assignedCurve = (curveData.assignments || {})[name] || "Flat";
  const profile = {
    name: safeName(name),
    house_curve: old.house_curve || assignedCurve,
    correction: merge(DEFAULT_CORRECTION, old.correction || {}),
    ...old,
    ...updates,
  };
  profile.correction = merge(DEFAULT_CORRECTION, updates.correction || old.correction || {});
  await writeJson(path.join(dir, "profile.json"), profile);
  return profile;
}

async function profileSummary(name) {
  const dir = profileDir(name);
  const files = await fs.readdir(dir);
  const profile = await ensureProfile(name);
  return {
    ...profile,
    recordings: files.filter(file => /^recording-.*(?:left|_L)\.wav$/i.test(file)).length,
    analysed: files.includes("measurement-left.npz") && files.includes("measurement-right.npz"),
    ready: files.includes("impulse-left.wav") && files.includes("impulse-right.wav")
      && files.includes("passthrough-left.wav") && files.includes("passthrough-right.wav"),
  };
}

async function listProfiles() {
  await fs.mkdir(UPLOADS, { recursive: true });
  const entries = await fs.readdir(UPLOADS, { withFileTypes: true });
  return Promise.all(entries.filter(entry => entry.isDirectory()).map(entry => profileSummary(entry.name)));
}

async function activeProfileName() {
  return (await readJson(ACTIVE_FILE, {})).name || null;
}

function wavDuration(file) {
  const buffer = fssync.readFileSync(file);
  let offset = 12, byteRate = 0, dataSize = 0;
  while (offset + 8 <= buffer.length) {
    const id = buffer.toString("ascii", offset, offset + 4);
    const size = buffer.readUInt32LE(offset + 4);
    if (id === "fmt ") byteRate = buffer.readUInt32LE(offset + 16);
    if (id === "data") { dataSize = size; break; }
    offset += 8 + size + (size & 1);
  }
  if (!byteRate || !dataSize) throw new Error(`Cannot read WAV duration: ${file}`);
  return dataSize / byteRate;
}

function camillaConfiguration(config, mode) {
  const cdsp = config.camilladsp;
  const passthrough = mode === "passthrough";
  const configuredGain = Number(cdsp.output_gains?.[cdsp.playback_device] ?? 0);
  const outputGain = Number.isFinite(configuredGain) ? Math.max(-30, Math.min(12, configuredGain)) : 0;
  return {
    devices: {
      samplerate: Number(config.sample_rate),
      chunksize: Number(cdsp.chunksize),
      queuelimit: Number(cdsp.queuelimit),
      target_level: Number(cdsp.target_level),
      adjust_period: Number(cdsp.adjust_period),
      enable_rate_adjust: true,
      capture: {
        type: "Alsa", channels: 2, device: cdsp.capture_device, format: "S32_LE",
      },
      playback: {
        type: "Alsa", channels: 2, device: cdsp.playback_device,
        format: cdsp.playback_format || "S16_LE",
      },
    },
    filters: {
      left_fir: {
        type: "Conv",
        parameters: { type: "Wav", filename: path.resolve(ROOT, passthrough ? cdsp.live_left_passthrough_wav : cdsp.live_left_wav), channel: 0 },
      },
      right_fir: {
        type: "Conv",
        parameters: { type: "Wav", filename: path.resolve(ROOT, passthrough ? cdsp.live_right_passthrough_wav : cdsp.live_right_wav), channel: 0 },
      },
      output_gain: {
        type: "Gain",
        parameters: { gain: outputGain },
      },
    },
    mixers: {},
    pipeline: [
      { type: "Filter", channels: [0], names: ["left_fir"] },
      { type: "Filter", channels: [1], names: ["right_fir"] },
      { type: "Filter", channels: [0, 1], names: ["output_gain"] },
    ],
  };
}

async function waitForCamilla(config) {
  const deadline = Date.now() + 8000;
  while (Date.now() < deadline) {
    try {
      await run("systemctl", ["is-active", "--quiet", config.restart_service]);
      await sleep(150);
      return;
    } catch { await sleep(150); }
  }
  throw new Error("CamillaDSP did not become ready");
}

async function writeCamillaConfiguration(mode) {
  const config = await getConfig();
  const cdsp = config.camilladsp;
  if (!cdsp.enabled) return config;
  await writeJson(cdsp.config_file, camillaConfiguration(config, mode));
  await run(cdsp.binary, ["--check", cdsp.config_file]);
  return config;
}

async function setPlaybackMode(mode) {
  if (!['passthrough', 'correction'].includes(mode)) throw Object.assign(new Error("Invalid mode"), { status: 400 });
  const config = await writeCamillaConfiguration(mode);
  if (config.camilladsp.enabled) {
    await run("sudo", ["systemctl", "kill", "-s", "HUP", config.camilladsp.restart_service]);
    await waitForCamilla(config.camilladsp);
  }
  playbackMode = mode;
  await writeJson(PLAYBACK_MODE_FILE, { mode });
  return mode;
}

async function restartCamilla(mode = playbackMode) {
  const config = await writeCamillaConfiguration(mode);
  if (!config.camilladsp.enabled || !config.camilladsp.restart_service) return;
  await run("sudo", ["systemctl", "restart", config.camilladsp.restart_service]);
  await waitForCamilla(config.camilladsp);
}

async function activateProfile(name) {
  const dir = profileDir(name);
  const config = await getConfig();
  await fs.copyFile(path.join(dir, "impulse-left.wav"), path.resolve(ROOT, config.camilladsp.live_left_wav));
  await fs.copyFile(path.join(dir, "impulse-right.wav"), path.resolve(ROOT, config.camilladsp.live_right_wav));
  await fs.copyFile(path.join(dir, "passthrough-left.wav"), path.resolve(ROOT, config.camilladsp.live_left_passthrough_wav));
  await fs.copyFile(path.join(dir, "passthrough-right.wav"), path.resolve(ROOT, config.camilladsp.live_right_passthrough_wav));
  await writeJson(ACTIVE_FILE, { name });
  playbackMode = "correction";
  await writeJson(PLAYBACK_MODE_FILE, { mode: playbackMode });
  await restartCamilla(playbackMode);
}

async function systemctl(action, services) {
  for (const service of services || []) {
    try { await run("sudo", ["systemctl", action, service]); }
    catch (error) { log("service warning", service, error.message); }
  }
}

async function suspendSourceServices() {
  const services = (await getConfig()).radio.pause_services_during_measurement || [];
  await systemctl("stop", services);
}

async function resumeSourceServices() {
  const services = (await getConfig()).radio.pause_services_during_measurement || [];
  await systemctl("start", [...services].reverse());
}

async function configuredCaptureDevice(config) {
  if (config.recording.capture_device) return config.recording.capture_device;
  const { stdout } = await run("arecord", ["-l"]);
  const match = stdout.match(/^card\s+(\d+):.*device\s+(\d+):/m);
  if (!match) throw new Error("No capture device configured or detected");
  return `hw:${match[1]},${match[2]}`;
}

function parseAlsaDevices(output, kind) {
  const devices = [];
  const pattern = /^card\s+(\d+):\s+([^\s]+)\s+\[([^\]]+)\],\s+device\s+(\d+):\s+([^\[]+)\[([^\]]+)\]/gm;
  for (const match of String(output || "").matchAll(pattern)) {
    const cardIndex = Number(match[1]);
    const card = match[2];
    const cardName = match[3].trim();
    const deviceNumber = Number(match[4]);
    const deviceName = match[6].trim();
    const text = `${card} ${cardName} ${deviceName}`.toLowerCase();
    const loopback = text.includes("loopback");
    const microphone = /\bmicrophone\b|\bmic\b/.test(text);
    let formats = [];
    if (kind === "playback") {
      try {
        const stream = fssync.readFileSync(`/proc/asound/card${cardIndex}/stream${deviceNumber}`, "utf8");
        const playback = stream.split(/^Capture:/m)[0].split(/^Playback:/m)[1] || "";
        formats = [...new Set([...playback.matchAll(/^\s*Format:\s+(\S+)/gm)]
          .map(format => format[1].replace(/^S24_3LE$/, "S24_3_LE")))];
      } catch (_error) { /* Non-USB and virtual devices may not expose stream metadata. */ }
    }
    const playbackFormat = ["S32_LE", "S24_3_LE", "S24_LE", "S16_LE"]
      .find(format => formats.includes(format)) || null;
    devices.push({
      id: `hw:CARD=${card},DEV=${deviceNumber}`,
      card_index: cardIndex,
      card,
      card_name: cardName,
      device: deviceNumber,
      device_name: deviceName,
      kind,
      loopback,
      recommended: kind === "capture" && microphone && !loopback,
      usable: !loopback,
      formats,
      playback_format: playbackFormat,
    });
  }
  return devices.sort((left, right) =>
    Number(right.recommended) - Number(left.recommended)
    || Number(left.loopback) - Number(right.loopback)
    || left.card_name.localeCompare(right.card_name)
    || left.device - right.device
  );
}

function canonicalAlsaDevice(id) {
  const match = String(id || "").match(/^hw:([^,]+),(\d+),\d+$/);
  return match ? `hw:CARD=${match[1]},DEV=${match[2]}` : String(id || "");
}

async function setMeasurementBalance(config, side) {
  const recording = config.recording;
  if (!recording.mixer_card || !recording.mixer_control) return;
  const level = Math.max(0, Math.min(100, Number(recording.measurement_level_percent)));
  const value = side === "left" ? `${level}%,0%` : `0%,${level}%`;
  await run("amixer", ["-c", recording.mixer_card, "set", recording.mixer_control, value]);
}

async function restoreBalance(config) {
  const recording = config.recording;
  if (!recording.mixer_card || !recording.mixer_control) return;
  const volume = await readJson(VOLUME_FILE, { left: 100, right: 100 });
  await run("amixer", ["-c", recording.mixer_card, "set", recording.mixer_control, `${volume.left || 100}%,${volume.right || 100}%`]);
}

async function recordSide(file, side, config) {
  const reference = path.resolve(ROOT, config.reference_wav);
  const pre = Number(config.recording.pre_roll_seconds || 0);
  const post = Number(config.recording.post_roll_seconds || 0);
  const duration = Math.ceil(wavDuration(reference) + pre + post);
  const capture = await configuredCaptureDevice(config);
  await setMeasurementBalance(config, side);
  const recorder = spawn("arecord", [
    "-D", capture, "-t", "wav", "-c", "1", "-r", String(config.sample_rate),
    "-f", "S16_LE", "-d", String(duration), file,
  ], { cwd: ROOT, stdio: ["ignore", "ignore", "pipe"] });
  let recorderError = "";
  recorder.stderr.on("data", data => { recorderError += data; });
  await sleep(pre * 1000);
  await run("aplay", ["-D", config.recording.playback_device, reference]);
  await new Promise((resolve, reject) => {
    recorder.once("error", reject);
    recorder.once("close", code => code === 0 ? resolve() : reject(new Error(`arecord exited ${code}: ${recorderError}`)));
  });
}

async function recordPair(name) {
  const config = await getConfig();
  const dir = profileDir(name);
  await ensureProfile(name);
  const files = await fs.readdir(dir);
  const numbers = files.map(file => Number((file.match(/^recording-(\d+)/) || [])[1])).filter(Number.isFinite);
  const number = String((numbers.length ? Math.max(...numbers) : 0) + 1).padStart(3, "0");
  const wasRadio = radioState.active ? { ...radioState } : null;
  if (wasRadio) await stopRadio({ resumeSources: false });
  await suspendSourceServices();
  await run("sudo", ["systemctl", "stop", config.camilladsp.restart_service]);
  try {
    await recordSide(path.join(dir, `recording-${number}-left.wav`), "left", config);
    await recordSide(path.join(dir, `recording-${number}-right.wav`), "right", config);
  } finally {
    await restoreBalance(config).catch(error => log(error.message));
    playbackMode = "correction";
    await writeJson(PLAYBACK_MODE_FILE, { mode: playbackMode }).catch(error => log(error.message));
    await restartCamilla(playbackMode).catch(error => log(error.message));
    if (wasRadio) {
      await playRadio(wasRadio.station, wasRadio.volume).catch(async error => {
        log(error.message);
        await resumeSourceServices();
      });
    } else {
      await resumeSourceServices();
    }
  }
}

function recordingsFor(files, side) {
  const suffix = side === "left" ? /(?:-left|_L)\.wav$/i : /(?:-right|_R)\.wav$/i;
  return files.filter(file => /^recording-/.test(file) && suffix.test(file)).sort();
}

async function analyseProfile(name) {
  const dir = profileDir(name);
  const files = await fs.readdir(dir);
  const config = await getConfig();
  for (const side of ["left", "right"]) {
    const recordings = recordingsFor(files, side);
    if (!recordings.length) throw new Error(`No ${side} recordings for ${name}`);
    await run("python3", [
      "processor.py", "analyse", "--profile-dir", dir, "--side", side,
      "--reference", path.resolve(ROOT, config.reference_wav), "--house-file", CURVES_FILE,
      ...recordings.map(file => path.join(dir, file)),
    ]);
  }
}

async function renderProfile(name) {
  await run("python3", ["processor.py", "render", "--profile-dir", profileDir(name), "--house-file", CURVES_FILE]);
}

async function getCurves() {
  const data = await readJson(CURVES_FILE, { version: 3, curves: {}, assignments: {} });
  if (!data.curves.Flat) data.curves.Flat = { points: [{ frequency: 20, gain_db: 0 }, { frequency: 20000, gain_db: 0 }] };
  if (!data.curves["Spoken Word"]) data.curves["Spoken Word"] = { points: [
    { frequency: 20, gain_db: -6 }, { frequency: 80, gain_db: -3 },
    { frequency: 180, gain_db: 0 }, { frequency: 2500, gain_db: 2 },
    { frequency: 6000, gain_db: 1 }, { frequency: 12000, gain_db: -3 },
    { frequency: 20000, gain_db: -6 },
  ] };
  return data;
}

async function stationByName(name) {
  const stations = await readJson(STATIONS_FILE, []);
  const station = stations.find(item => item.name === name);
  if (!station) throw Object.assign(new Error("Unknown station"), { status: 404 });
  return station;
}

function mpvCommand(command) {
  return new Promise((resolve, reject) => {
    const socket = net.createConnection({ path: RADIO_SOCKET });
    let data = "";
    const timeout = setTimeout(() => { socket.destroy(); reject(new Error("Radio IPC timed out")); }, 1500);
    socket.on("error", error => { clearTimeout(timeout); reject(error); });
    socket.on("data", chunk => {
      data += chunk;
      const newline = data.indexOf("\n");
      if (newline < 0) return;
      clearTimeout(timeout);
      socket.end();
      try {
        const response = JSON.parse(data.slice(0, newline));
        response.error === "success" ? resolve(response.data) : reject(new Error(response.error));
      } catch (error) { reject(error); }
    });
    socket.on("connect", () => socket.write(`${JSON.stringify({ command })}\n`));
  });
}

async function radioSocketExists() {
  try { await fs.access(RADIO_SOCKET); return true; }
  catch { return false; }
}

async function readRadioPid() {
  try {
    const pid = Number((await fs.readFile(RADIO_PID_FILE, "utf8")).trim());
    if (!Number.isInteger(pid) || pid <= 1) return null;
    process.kill(pid, 0);
    return pid;
  } catch { return null; }
}

async function clearRadioRuntimeFiles(expectedPid = null) {
  if (expectedPid !== null) {
    try {
      const stored = Number((await fs.readFile(RADIO_PID_FILE, "utf8")).trim());
      if (stored !== expectedPid) return;
    } catch { /* Already removed. */ }
  }
  await Promise.all([
    fs.rm(RADIO_PID_FILE, { force: true }),
    fs.rm(RADIO_SOCKET, { force: true }),
  ]);
}

async function refreshRadioState() {
  try {
    radioState.title = await mpvCommand(["get_property", "media-title"]);
    radioState.active = true;
    radioState.error = null;
    radioOwnsSources = true;
  } catch {
    if (!radioProcess && !(await readRadioPid())) radioState.active = false;
  }
  return radioState;
}

async function playRadio(name, requestedVolume) {
  const station = await stationByName(name);
  const config = await getConfig();
  const settings = await readJson(RADIO_SETTINGS_FILE, { volume: config.radio.default_volume });
  const volume = Math.max(0, Math.min(100, Number(requestedVolume ?? settings.volume)));
  await refreshRadioState();
  if (radioState.active && radioState.station === station.name) {
    if (radioState.volume !== volume) await mpvCommand(["set_property", "volume", volume]);
    radioState.volume = volume;
    await writeJson(RADIO_SETTINGS_FILE, { volume });
    return radioState;
  }
  await stopRadio({ resumeSources: false });
  await suspendSourceServices();
  radioOwnsSources = true;
  await clearRadioRuntimeFiles();
  const args = [
    "--no-video", "--idle=no", "--really-quiet", `--audio-device=alsa/${config.radio.alsa_device}`,
    `--input-ipc-server=${RADIO_SOCKET}`, `--volume=${volume}`, station.url,
  ];
  const child = spawn("mpv", args, { stdio: "ignore" });
  radioProcess = child;
  radioState = { active: true, station: station.name, volume, error: null };
  await writeJson(RADIO_SETTINGS_FILE, { volume });
  await fs.writeFile(RADIO_PID_FILE, `${child.pid}\n`);
  child.once("close", code => {
    clearRadioRuntimeFiles(child.pid).catch(error => log("radio cleanup warning", error.message));
    if (radioProcess !== child) return;
    radioProcess = null;
    radioState = { ...radioState, active: false, error: code ? `mpv exited ${code}` : null };
    if (radioOwnsSources) {
      radioOwnsSources = false;
      resumeSourceServices().catch(error => log("source resume warning", error.message));
    }
  });
  child.once("error", error => {
    clearRadioRuntimeFiles(child.pid).catch(cleanupError => log("radio cleanup warning", cleanupError.message));
    if (radioProcess === child) {
      radioState = { ...radioState, active: false, error: error.message };
      radioProcess = null;
      if (radioOwnsSources) {
        radioOwnsSources = false;
        resumeSourceServices().catch(resumeError => log("source resume warning", resumeError.message));
      }
    }
  });
  let ready = false;
  for (let attempt = 0; attempt < 25; attempt++) {
    try { await fs.access(RADIO_SOCKET); ready = true; break; }
    catch { await sleep(100); }
  }
  if (!ready) {
    await stopRadio();
    throw new Error(radioState.error || "Radio player did not open its control socket");
  }
  return radioState;
}

async function stopRadio({ resumeSources = true } = {}) {
  const child = radioProcess;
  const socketPresent = await radioSocketExists();
  const storedPid = await readRadioPid();
  const shouldResume = resumeSources && (radioOwnsSources || Boolean(child) || socketPresent || Boolean(storedPid));
  radioOwnsSources = false;

  if (socketPresent) {
    try { await mpvCommand(["quit"]); }
    catch (error) { log("radio IPC quit warning", error.message); }
  }

  const pid = child?.pid || storedPid;
  if (child) {
    await Promise.race([
      new Promise(resolve => child.once("close", resolve)),
      sleep(1200),
    ]);
  }
  if (pid) {
    try { process.kill(pid, 0); process.kill(pid, "SIGTERM"); }
    catch { /* It already exited after the IPC request. */ }
    await sleep(250);
    try { process.kill(pid, 0); process.kill(pid, "SIGKILL"); }
    catch { /* It has exited. */ }
  }

  radioProcess = null;
  radioState = { ...radioState, active: false, title: null, error: null };
  await clearRadioRuntimeFiles();
  if (shouldResume) await resumeSourceServices();
  return radioState;
}

const app = express();
app.use(express.json({ limit: "1mb" }));
app.use(express.static(WEB, {
  setHeaders(response, file) {
    if (path.extname(file).toLowerCase() === ".html") {
      response.setHeader("Cache-Control", "no-store");
    }
  },
}));
app.get("/radio", (_req, res) => res.sendFile(path.join(WEB, "radio.html")));

app.get("/api/state", async (_req, res, next) => {
  try { res.json({ profiles: await listProfiles(), activeProfile: await activeProfileName(), playbackMode, operation, curves: await getCurves(), radio: radioState }); }
  catch (error) { next(error); }
});
app.post("/api/profiles", async (req, res, next) => {
  try { res.json(await ensureProfile(req.body.name, { correction: req.body.correction })); }
  catch (error) { next(error); }
});
app.put("/api/profiles/:name", async (req, res, next) => {
  try { res.json(await ensureProfile(req.params.name, req.body)); }
  catch (error) { next(error); }
});
app.post("/api/profiles/:name/record", async (req, res, next) => {
  try { await exclusive(`Recording ${req.params.name}`, () => recordPair(req.params.name)); res.json(await profileSummary(req.params.name)); }
  catch (error) { next(error); }
});
app.delete("/api/profiles/:name/recordings", async (req, res, next) => {
  try {
    const dir = profileDir(req.params.name);
    const files = await fs.readdir(dir);
    await Promise.all(files.filter(file => /^recording-.*\.wav$/i.test(file)).map(file => fs.rm(path.join(dir, file))));
    res.json(await profileSummary(req.params.name));
  } catch (error) { next(error); }
});
app.post("/api/profiles/:name/analyse", async (req, res, next) => {
  try { await exclusive(`Analysing ${req.params.name}`, () => analyseProfile(req.params.name)); res.json(await profileSummary(req.params.name)); }
  catch (error) { next(error); }
});
app.post("/api/profiles/:name/render", async (req, res, next) => {
  try { await exclusive(`Rendering ${req.params.name}`, () => renderProfile(req.params.name)); res.json(await profileSummary(req.params.name)); }
  catch (error) { next(error); }
});
app.post("/api/profiles/:name/activate", async (req, res, next) => {
  try { await exclusive(`Activating ${req.params.name}`, () => activateProfile(req.params.name)); res.json({ activeProfile: req.params.name, playbackMode }); }
  catch (error) { next(error); }
});
app.get("/api/profiles/:name/analysis/:side", (req, res, next) => {
  try {
    if (!["left", "right"].includes(req.params.side)) throw Object.assign(new Error("Invalid side"), { status: 400 });
    res.sendFile(path.join(profileDir(req.params.name), `analysis-${req.params.side}.png`));
  } catch (error) { next(error); }
});
app.post("/api/playback-mode", async (req, res, next) => {
  try { res.json({ playbackMode: await setPlaybackMode(req.body.mode) }); }
  catch (error) { next(error); }
});
app.get("/api/curves", async (_req, res, next) => { try { res.json(await getCurves()); } catch (error) { next(error); } });
app.put("/api/curves/:name", async (req, res, next) => {
  try {
    const name = safeName(req.params.name), data = await getCurves();
    data.curves[name] = { points: validatedCurvePoints(req.body.points) };
    await writeJson(CURVES_FILE, data);
    res.json(data);
  } catch (error) { next(error); }
});
app.delete("/api/curves/:name", async (req, res, next) => {
  try {
    const name = safeName(req.params.name);
    if (name === "Flat") throw Object.assign(new Error("Flat cannot be deleted"), { status: 400 });
    const data = await getCurves(); delete data.curves[name];
    for (const profile of await listProfiles()) if (profile.house_curve === name) await ensureProfile(profile.name, { house_curve: "Flat" });
    await writeJson(CURVES_FILE, data); res.json(data);
  } catch (error) { next(error); }
});
app.post("/api/profiles/:name/curve", async (req, res, next) => {
  try {
    const name = safeName(req.params.name), curve = safeName(req.body.curve), data = await getCurves();
    if (!data.curves[curve]) throw Object.assign(new Error("Unknown curve"), { status: 404 });
    await exclusive(`Applying ${curve} to ${name}`, async () => {
      await ensureProfile(name, { house_curve: curve });
      if (!(await profileSummary(name)).analysed) {
        throw Object.assign(new Error("Analyse this sound system before applying a house curve"), { status: 400 });
      }
      await renderProfile(name);
      await activateProfile(name);
    });
    res.json({ ...(await profileSummary(name)), activeProfile: name, playbackMode });
  } catch (error) { next(error); }
});
app.get("/api/hardware", async (_req, res, next) => {
  try {
    const [capture, playback] = await Promise.all([run("arecord", ["-l"]), run("aplay", ["-l"])]);
    res.json({
      capture: capture.stdout,
      playback: playback.stdout,
      capture_devices: parseAlsaDevices(capture.stdout, "capture"),
      playback_devices: parseAlsaDevices(playback.stdout, "playback"),
      config: await getConfig(),
    });
  } catch (error) { next(error); }
});
app.post("/api/output-gain/preview", async (req, res, next) => {
  try {
    const config = await getConfig(), device = String(req.body?.device || "");
    const activeDevice = String(config.camilladsp?.playback_device || "");
    if (canonicalAlsaDevice(device) !== canonicalAlsaDevice(activeDevice)) {
      throw Object.assign(new Error("Save the output selection before previewing its gain"), { status: 409 });
    }
    const requested = Number(req.body?.gain_db);
    if (!Number.isFinite(requested) || requested < -30 || requested > 12) {
      throw Object.assign(new Error("Gain must be between -30 and +12 dB"), { status: 400 });
    }
    const saved = Number(config.camilladsp?.output_gains?.[device]
      ?? config.camilladsp?.output_gains?.[activeDevice] ?? 0);
    const previewOffset = requested - (Number.isFinite(saved) ? saved : 0);
    const response = await camillaCommand(config.camilladsp, { SetVolume: previewOffset });
    if (response?.SetVolume?.result !== "Ok") throw new Error("CamillaDSP rejected the gain preview");
    res.json({ device, gain_db: requested, preview_offset_db: previewOffset });
  } catch (error) { next(error); }
});
app.put("/api/config", async (req, res, next) => {
  try {
    const previous = await getConfig();
    const config = merge(previous, req.body || {});
    await writeJson(CONFIG_FILE, config);
    const activeDevice = config.camilladsp?.playback_device;
    const playbackChanged = activeDevice !== previous.camilladsp?.playback_device
      || config.camilladsp?.playback_format !== previous.camilladsp?.playback_format
      || Number(config.camilladsp?.output_gains?.[activeDevice] ?? 0)
        !== Number(previous.camilladsp?.output_gains?.[activeDevice] ?? 0);
    if (playbackChanged && config.camilladsp?.enabled) {
      try { await restartCamilla(); }
      catch (error) {
        await writeJson(CONFIG_FILE, previous);
        await restartCamilla().catch(rollbackError => log("CamillaDSP rollback warning", rollbackError.message));
        throw error;
      }
    }
    res.json(config);
  }
  catch (error) { next(error); }
});
app.get("/api/radio/stations", async (_req, res, next) => { try { res.json(await readJson(STATIONS_FILE, [])); } catch (error) { next(error); } });
app.get("/api/radio/status", async (_req, res) => res.json(await refreshRadioState()));
app.post("/api/radio/play", async (req, res, next) => { try { res.json(await queueRadioAction(() => playRadio(req.body.station, req.body.volume))); } catch (error) { next(error); } });
app.post("/api/radio/stop", async (_req, res, next) => { try { res.json(await queueRadioAction(() => stopRadio())); } catch (error) { next(error); } });
app.post("/api/radio/volume", async (req, res, next) => {
  try {
    res.json(await queueRadioAction(async () => {
      const volume = Math.max(0, Math.min(100, Number(req.body.volume)));
      await writeJson(RADIO_SETTINGS_FILE, { volume });
      if ((await refreshRadioState()).active) await mpvCommand(["set_property", "volume", volume]);
      radioState.volume = volume;
      return radioState;
    }));
  } catch (error) { next(error); }
});

app.use((error, _req, res, _next) => {
  log("error", error.stack || error.message);
  res.status(error.status || 500).json({ error: error.message || String(error) });
});

async function start() {
  await fs.mkdir(UPLOADS, { recursive: true });
  const config = await getConfig();
  const savedMode = (await readJson(PLAYBACK_MODE_FILE, { mode: "correction" })).mode;
  playbackMode = ["correction", "passthrough"].includes(savedMode) ? savedMode : "correction";
  const radioSettings = await readJson(RADIO_SETTINGS_FILE, { volume: config.radio.default_volume });
  radioState.volume = radioSettings.volume;
  const port = Number(process.env.PORT || config.port);
  app.listen(port, () => log(`Room correction app listening on ${port}`));
}

start().catch(error => { console.error(error); process.exitCode = 1; });
