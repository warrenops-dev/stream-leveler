#!/usr/bin/env python3
"""stream-leveler: clean up and level the audio of a live stream in real time.

It sits between your streaming software and YouTube, X, or anything else that
accepts RTMP. Video is passed through untouched. Audio gets noise removal,
speaker leveling, a loudness target and a peak limiter.

All of the signal processing is done by ffmpeg. This file only builds the
ffmpeg command, keeps it running, and keeps stream keys out of the logs.

    stream-leveler check
    stream-leveler fetch-model
    stream-leveler file in.mp4 out.mp4
    stream-leveler relay --out rtmps://a.rtmps.youtube.com/live2/YOUR-KEY
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

__version__ = "0.1.0"

# The neural noise model is the stock RNNoise model (the one Xiph ships, and the
# same family OBS uses for its noise suppression filter), in the text format
# ffmpeg's arnndn filter reads. It is downloaded once by `fetch-model`, from a
# pinned commit, and checked against a pinned SHA-256 before it is used.
MODEL_NAME = "std.rnnn"
MODEL_URL = (
    "https://raw.githubusercontent.com/richardpl/arnndn-models/"
    "0fda24c46d78f0207d820bb970fbe85c1971b39c/std.rnnn"
)
MODEL_SHA256 = "6b8943dc4a9b6b24425873992a44f29c0577503276456af46a8854774faeb294"

DEFAULT_INPUT = "rtmp://127.0.0.1:1935/live/in"

REQUIRED_FILTERS = ("highpass", "dynaudnorm", "acompressor", "alimiter", "volume", "aresample")
OPTIONAL_FILTERS = ("arnndn", "afftdn", "ebur128")

# With the leveler set to an RMS target of 0.1 and the compressor below, speech
# comes out of the compressor at about this loudness. The final gain stage adds
# the difference to reach the requested target. Measured on the test fixture;
# real voices land within a couple of LU of it.
CALIBRATED_LUFS = -22.1

# How far under the requested ceiling the limiter is set. See build_chain.
LIMITER_MARGIN_DB = 0.8


def model_dir() -> Path:
    override = os.environ.get("STREAM_LEVELER_HOME")
    base = Path(override) if override else Path.home() / ".stream-leveler"
    return base / "models"


def default_model_path() -> Path:
    return model_dir() / MODEL_NAME


def die(message: str, code: int = 2) -> "NoReturn":  # noqa: F821
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(code)


# --------------------------------------------------------------------------
# ffmpeg discovery
# --------------------------------------------------------------------------

def find_tool(name: str) -> str:
    override = os.environ.get(f"STREAM_LEVELER_{name.upper()}")
    path = override or shutil.which(name)
    if not path:
        die(
            f"{name} was not found. Install ffmpeg (https://ffmpeg.org/download.html) "
            f"and make sure `{name}` is on your PATH."
        )
    return path


def ffmpeg_features(ffmpeg: str) -> dict:
    """Return the filters and protocols this ffmpeg build has."""
    def listing(flag: str) -> str:
        return subprocess.run(
            [ffmpeg, "-hide_banner", flag], capture_output=True, text=True, errors="replace"
        ).stdout

    filters = set()
    for line in listing("-filters").splitlines():
        parts = line.split()
        if len(parts) >= 3 and "->" in parts[2]:
            filters.add(parts[1])
    protocols = {p.strip() for p in listing("-protocols").splitlines() if p.strip() and ":" not in p}
    version = subprocess.run([ffmpeg, "-version"], capture_output=True, text=True).stdout.splitlines()
    # The leveler relies on two dynaudnorm options that older ffmpeg builds lack.
    leveler_help = subprocess.run(
        [ffmpeg, "-hide_banner", "-h", "filter=dynaudnorm"], capture_output=True, text=True, errors="replace"
    ).stdout
    leveler_ok = all(re.search(rf"^\s+{name}\s", leveler_help, re.M) for name in ("overlap", "threshold"))
    return {
        "filters": filters,
        "protocols": protocols,
        "version": version[0] if version else "unknown",
        "leveler_ok": leveler_ok,
    }


OLD_FFMPEG = (
    "this ffmpeg is too old for the leveler (its dynaudnorm filter has no overlap/threshold options). "
    "Install a current ffmpeg, or pass --no-level."
)


# --------------------------------------------------------------------------
# audio chain
# --------------------------------------------------------------------------

@dataclass
class Audio:
    target_lufs: float = -16.0
    ceiling_db: float = -1.5
    denoise: str = "auto"  # auto | rnn | fft | off
    rnn_model: str | None = None
    level: bool = True
    max_boost_db: float = 30.0
    highpass_hz: int = 80


def quote_filter_path(path: Path) -> str:
    """Quote a file path for use as a filter option value.

    ffmpeg parses a filter string twice (graph level, then option level), and
    on Windows a path holds a colon, which is the option separator. Forward
    slashes plus an escaped colon inside single quotes survives both passes.
    """
    text = str(path.resolve()).replace("\\", "/")
    if "'" in text:
        die(f"the model path contains a quote character, which ffmpeg cannot take: {text}")
    return "'" + text.replace(":", "\\:") + "'"


def resolve_denoise(audio: Audio, filters: set, fetch: bool = True) -> tuple[str, Path | None, str | None]:
    """Decide which noise removal to use. Returns (mode, model_path, notice).

    In auto mode, if the neural model is not installed yet, it is downloaded
    once (about 300 KB). If that fails, basic noise removal is used instead.
    """
    want = audio.denoise
    if want == "off":
        return "off", None, None
    model = Path(audio.rnn_model).expanduser() if audio.rnn_model else default_model_path()
    have_model = model.is_file()
    if want == "auto" and fetch and not have_model and not audio.rnn_model and "arnndn" in filters:
        say("The neural noise model is not installed yet. Downloading it once (about 300 KB).")
        have_model = fetch_model(quiet=True)
    if want in ("auto", "rnn"):
        if "arnndn" in filters and have_model:
            return "rnn", model, None
        if want == "rnn":
            if "arnndn" not in filters:
                die("this ffmpeg build has no arnndn filter, so neural noise removal is not available.")
            die(f"noise model not found at {model}. Run `stream-leveler fetch-model` first.")
    if "afftdn" in filters:
        notice = None
        if want == "auto":
            notice = (
                "using basic noise removal. The neural version is much stronger: "
                "run `stream-leveler fetch-model` when you are online."
            )
        return "fft", None, notice
    return "off", None, "this ffmpeg build has no noise removal filter; continuing without it."


def build_chain(audio: Audio, mode: str, model: Path | None) -> str:
    """Build the ffmpeg audio filter chain."""
    parts = ["aresample=48000", f"highpass=f={int(audio.highpass_hz)}"]
    if mode == "rnn":
        parts.append(f"arnndn=m={quote_filter_path(model)}")
    elif mode == "fft":
        parts.append("afftdn=nr=12:nf=-50:tn=1")
    if audio.level:
        max_gain = min(100.0, max(1.0, 10 ** (audio.max_boost_db / 20)))
        # Short overlapping frames and a small smoothing window, so a quiet
        # speaker is brought up within about a quarter of a second of starting
        # to talk. A longer window sounds smoother on one voice but leaves the
        # first and last second of a quiet speaker's turn too low.
        # t is the level below which a frame is treated as a pause and left
        # alone. Without it the leveler turns the hiss up in every gap.
        parts.append(f"dynaudnorm=f=150:g=7:o=0.5:p=0.95:m={max_gain:.2f}:r=0.1:t=0.01")
        parts.append("acompressor=threshold=-20dB:ratio=3:attack=5:release=120")
        parts.append(f"volume={audio.target_lufs - CALIBRATED_LUFS:.1f}dB")
    # alimiter limits sample peaks, and the true peak between samples can sit
    # more than a decibel higher. Running the limiter at four times the sample
    # rate, 0.8 dB under the requested ceiling, keeps the true peak under the
    # ceiling as well. Measured on real speech.
    limit = min(1.0, max(0.0625, 10 ** ((audio.ceiling_db - LIMITER_MARGIN_DB) / 20)))
    parts.append("aresample=192000")
    parts.append(f"alimiter=limit={limit:.4f}:level=0:attack=5:release=50")
    parts.append("aresample=48000")
    return ",".join(parts)


def describe_audio(audio: Audio, mode: str) -> str:
    noise = {"rnn": "neural", "fft": "basic", "off": "off"}[mode]
    bits = [f"noise removal {noise}"]
    if audio.level:
        bits.append(f"leveling on, target {audio.target_lufs:g} LUFS")
    else:
        bits.append("leveling off")
    bits.append(f"peak ceiling {audio.ceiling_db:g} dB")
    return ", ".join(bits)


# --------------------------------------------------------------------------
# secrets
# --------------------------------------------------------------------------

SECRET_QUERY = re.compile(r"pass|key|token|secret|streamid|auth|sig", re.I)
MIN_SECRET = 8


def secrets_in(url: str) -> list[str]:
    """Pull the parts of a URL that should never be printed."""
    found = []
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return found
    segments = [s for s in parts.path.split("/") if s]
    if segments:
        found.append(segments[-1])
    for key, value in urllib.parse.parse_qsl(parts.query):
        if SECRET_QUERY.search(key):
            found.append(value)
    if parts.password:
        found.append(parts.password)
    return [s for s in found if len(s) >= MIN_SECRET]


def make_redactor(urls: list[str]):
    secrets = sorted({s for u in urls for s in secrets_in(u)}, key=len, reverse=True)

    def redact(text: str) -> str:
        for secret in secrets:
            text = text.replace(secret, "***")
        return text

    return redact


def expand_env(value: str) -> str:
    """Replace ${NAME} with the environment variable NAME."""
    def swap(match):
        name = match.group(1)
        if name not in os.environ:
            die(f"environment variable {name} is not set (it is used in a URL or config value).")
        return os.environ[name]

    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", swap, value)


# --------------------------------------------------------------------------
# relay
# --------------------------------------------------------------------------

@dataclass
class Relay:
    input: str
    listen: bool
    outputs: list
    record_dir: str | None
    audio_bitrate_k: int
    once: bool
    allow_any_key: bool


def scheme_of(url: str) -> str:
    return url.split("://", 1)[0].lower() if "://" in url else ""


def prepare_input(url: str, listen: bool) -> tuple[list, str]:
    scheme = scheme_of(url)
    if not listen:
        return [], url
    if scheme == "rtmp":
        return ["-listen", "1"], url
    if scheme == "srt":
        if "mode=" not in url:
            url += ("&" if "?" in url else "?") + "mode=listener"
        return [], url
    die(
        f"cannot listen on a {scheme or 'unknown'}:// address. Use rtmp:// or srt://, "
        "or pass --no-listen to connect out to an existing server instead."
    )


def build_relay_cmd(ffmpeg: str, relay: Relay, chain: str, record_path: Path | None) -> list:
    """Build the ffmpeg command for one relay session.

    The audio is processed once, then split, so every destination (and the
    local recording) gets the same sound. Each destination is its own ffmpeg
    output rather than a branch of the tee muxer: tee cannot copy video that
    arrived over SRT/MPEG-TS into FLV, and this way one code path covers both.
    The cost is that if one destination fails, ffmpeg stops and the wrapper
    starts everything again.
    """
    in_opts, in_url = prepare_input(relay.input, relay.listen)
    targets = [("flv", url, ["-flvflags", "no_duration_filesize"]) for url in relay.outputs]
    if record_path is not None:
        targets.append(("matroska", str(record_path), []))
    labels = [f"[a{index}]" for index in range(len(targets))]
    if len(targets) == 1:
        graph = f"[0:a:0]{chain}{labels[0]}"
    else:
        graph = f"[0:a:0]{chain},asplit={len(targets)}{''.join(labels)}"
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostats",
        "-progress", "pipe:1", "-stats_period", "1",
        *in_opts, "-i", in_url,
        "-filter_complex", graph,
    ]
    for label, (fmt, destination, extra) in zip(labels, targets):
        cmd += [
            "-map", "0:v:0?", "-map", label,
            "-c:v", "copy",
            "-c:a", "aac", "-b:a", f"{relay.audio_bitrate_k}k", "-ar", "48000", "-ac", "2",
            *extra, "-f", fmt, destination,
        ]
    return cmd


def encoder_hint(url: str) -> str | None:
    """Say what to type into the streaming software for an rtmp listen address."""
    if scheme_of(url) != "rtmp":
        return None
    parts = urllib.parse.urlsplit(url)
    segments = [s for s in parts.path.split("/") if s]
    if len(segments) < 2:
        return None
    server = f"rtmp://{parts.netloc}/{'/'.join(segments[:-1])}"
    return f"server {server}   stream key {segments[-1]}"


def is_loopback(url: str) -> bool:
    host = urllib.parse.urlsplit(url).hostname or ""
    return host in ("127.0.0.1", "localhost", "::1")


REJECT_PATTERNS = ("Unexpected stream", "App field don't match up")


class Session:
    """One run of ffmpeg: from waiting for the encoder to the stream ending."""

    def __init__(self, cmd: list, redact, enforce_key: bool, status_every: float):
        self.cmd = cmd
        self.redact = redact
        self.enforce_key = enforce_key
        self.status_every = status_every
        self.connected = False
        self.rejected = False
        self.quiet = False
        self.started = time.monotonic()
        self.proc: subprocess.Popen | None = None

    def start(self):
        self.proc = subprocess.Popen(
            self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, errors="replace", bufsize=1,
        )
        threading.Thread(target=self._read_log, daemon=True).start()
        threading.Thread(target=self._read_progress, daemon=True).start()

    def _read_log(self):
        for line in self.proc.stderr:
            line = line.rstrip()
            if not line:
                continue
            if self.enforce_key and any(p in line for p in REJECT_PATTERNS):
                if not self.rejected:
                    self.rejected = True
                    say("Rejected a sender that used the wrong address or stream key.")
                    self.kill()
                continue
            if "Error during demuxing: I/O error" in line:
                # How ffmpeg reports the sender hanging up. "Stream ended" follows.
                say("  The sender closed the connection.")
                continue
            if not self.quiet:
                say("  ffmpeg: " + self.redact(line))

    def _read_progress(self):
        block = {}
        last_status = 0.0
        slow_since = None
        for line in self.proc.stdout:
            key, _, value = line.strip().partition("=")
            block[key] = value
            if key != "progress":
                continue
            now = time.monotonic()
            if not self.connected:
                self.connected = True
                say("Encoder connected. Processed stream is going out.")
                last_status = now
            speed = _float(block.get("speed", "").rstrip("x"))
            if speed is not None and speed < 0.95 and now - self.started > 30:
                slow_since = slow_since or now
                if now - slow_since > 20:
                    say(f"Warning: running at {speed:.2f}x. This machine is not keeping up in real time.")
                    slow_since = now
            else:
                slow_since = None
            if self.status_every and now - last_status >= self.status_every:
                clock = (block.get("out_time") or "").split(".")[0]
                say(f"  live {clock}  speed {block.get('speed', '?').strip()}")
                last_status = now
            block = {}

    def stop(self, wait: float = 8.0):
        """Ask ffmpeg to finish cleanly so the recording is closed properly."""
        if self.proc is None or self.proc.poll() is not None:
            return
        try:
            self.proc.stdin.write("q")
            self.proc.stdin.flush()
        except (OSError, ValueError):
            pass
        try:
            self.proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            self.kill()

    def kill(self):
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.kill()
            except OSError:
                pass


def _float(text: str):
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def say(message: str):
    print(message, flush=True)


def _raise_interrupt(signum, frame):
    raise KeyboardInterrupt


def run_relay(relay: Relay, audio: Audio, dry_run: bool = False, status_every: float = 30.0) -> int:
    ffmpeg = find_tool("ffmpeg")
    features = ffmpeg_features(ffmpeg)
    missing = [f for f in REQUIRED_FILTERS if f not in features["filters"]]
    if missing:
        die(f"this ffmpeg build is missing filters: {', '.join(missing)}. Run `stream-leveler check`.")
    if audio.level and not features["leveler_ok"]:
        die(OLD_FFMPEG)
    if not relay.outputs:
        die("no destination given. Pass at least one --out URL (or `outputs` in the config file).")
    prepare_input(relay.input, relay.listen)  # fail early on an address we cannot use
    mode, model, notice = resolve_denoise(audio, features["filters"], fetch=not dry_run)
    chain = build_chain(audio, mode, model)
    redact = make_redactor(relay.outputs + [relay.input])

    say(f"stream-leveler {__version__}")
    say(f"  in     {redact(relay.input)}" + ("  (listening)" if relay.listen else "  (connecting out)"))
    for index, url in enumerate(relay.outputs, 1):
        say(f"  out {index}  {redact(url)}")
    if relay.record_dir:
        say(f"  record {Path(relay.record_dir).resolve()}")
    say(f"  audio  {describe_audio(audio, mode)}")
    if notice:
        say(f"  note   {notice}")
    if relay.listen and not is_loopback(relay.input):
        if scheme_of(relay.input) == "srt":
            if "passphrase=" not in relay.input:
                say(
                    "  note   listening on a network address with no passphrase: anyone who finds the port "
                    "can send to it. Add ?passphrase=... to the address. See README, 'Running it on a server'."
                )
        else:
            say(
                "  note   listening on a network address. An rtmp:// listener has no real login; "
                "the stream key check is best effort. See README, 'Running it on a server'."
            )
    hint = encoder_hint(relay.input) if relay.listen else None

    if dry_run:
        say("")
        say("ffmpeg command (keys hidden):")
        say("  " + redact(subprocess.list2cmdline(build_relay_cmd(ffmpeg, relay, chain, _record_path(relay)))))
        return 0

    for signame in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, signame):
            try:
                signal.signal(getattr(signal, signame), _raise_interrupt)
            except (ValueError, OSError):
                pass

    quick_failures = 0
    session = None
    try:
        while True:
            record_path = _record_path(relay)
            if record_path is not None:
                record_path.parent.mkdir(parents=True, exist_ok=True)
            cmd = build_relay_cmd(ffmpeg, relay, chain, record_path)
            session = Session(cmd, redact, relay.listen and not relay.allow_any_key, status_every)
            if relay.listen:
                say("")
                say("Waiting for your streaming software. Ctrl+C to quit.")
                if hint:
                    say(f"  Point it at:  {hint}")
            else:
                say("")
                say("Connecting to the source. Ctrl+C to quit.")
            session.start()
            while session.proc.poll() is None:  # a plain wait() cannot be interrupted on Windows
                time.sleep(0.2)
            code = session.proc.returncode
            lasted = time.monotonic() - session.started
            time.sleep(0.2)  # let the log reader print the last lines

            if session.rejected:
                time.sleep(0.5)
                continue
            if session.connected:
                quick_failures = 0
                say("Stream ended." + (f" Recording saved: {record_path}" if record_path else ""))
                if relay.once:
                    return 0
            else:
                if record_path is not None and record_path.exists() and record_path.stat().st_size == 0:
                    record_path.unlink()
                quick_failures = quick_failures + 1 if lasted < 5 else 0
                if relay.once:
                    say(f"ffmpeg stopped before a stream started (exit code {code}).")
                    return 1
                if quick_failures >= 5:
                    die(
                        "ffmpeg keeps stopping straight away. Read the ffmpeg lines above: "
                        "the usual causes are a port already in use, or a wrong destination URL or key.",
                        code=1,
                    )
                say(f"ffmpeg stopped (exit code {code}). Starting again.")
            time.sleep(1.0)
    except KeyboardInterrupt:
        if session is not None:
            session.quiet = True  # ffmpeg complains as it is interrupted; that is not news
        say("")
        say("Stopping.")
        if session is not None:
            session.stop()
        return 0


def _record_path(relay: Relay) -> Path | None:
    if not relay.record_dir:
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return Path(relay.record_dir).resolve() / f"stream-leveler-{stamp}.mkv"


# --------------------------------------------------------------------------
# file, measure, check, fetch-model
# --------------------------------------------------------------------------

AUDIO_ONLY_EXT = {".wav", ".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus"}


def run_file(src: str, dst: str, audio: Audio, overwrite: bool) -> int:
    ffmpeg = find_tool("ffmpeg")
    features = ffmpeg_features(ffmpeg)
    if not Path(src).is_file():
        die(f"input file not found: {src}")
    if Path(dst).exists() and not overwrite:
        die(f"{dst} already exists. Pass --overwrite to replace it.")
    if audio.level and not features["leveler_ok"]:
        die(OLD_FFMPEG)
    mode, model, notice = resolve_denoise(audio, features["filters"])
    chain = build_chain(audio, mode, model)
    say(f"audio  {describe_audio(audio, mode)}")
    if notice:
        say(f"note   {notice}")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-stats", "-y", "-i", src]
    if Path(dst).suffix.lower() in AUDIO_ONLY_EXT:
        cmd += ["-vn", "-af", chain, "-ar", "48000"]
    else:
        cmd += ["-map", "0:v:0?", "-map", "0:a:0", "-c:v", "copy", "-af", chain,
                "-c:a", "aac", "-b:a", "160k", "-ar", "48000"]
    cmd.append(dst)
    code = subprocess.run(cmd).returncode
    if code == 0:
        say(f"wrote  {Path(dst).resolve()}")
    return code


def measure(path: str, start: float | None = None, end: float | None = None) -> dict:
    """Measure loudness of a file (or a slice of it) with ffmpeg's EBU R128 meter."""
    ffmpeg = find_tool("ffmpeg")
    chain = "ebur128=peak=true"
    if start is not None and end is not None:
        chain = f"atrim={start}:{end},asetpts=PTS-STARTPTS," + chain
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostats", "-i", path, "-map", "0:a:0", "-af", chain, "-f", "null", "-"],
        capture_output=True, text=True, errors="replace",
    )
    text = result.stderr
    summary = text[text.rfind("Summary:"):] if "Summary:" in text else ""
    def grab(pattern):
        match = re.search(pattern, summary)
        return _float(match.group(1)) if match else None
    values = {
        "integrated_lufs": grab(r"I:\s+(-?[\d.]+) LUFS"),
        "loudness_range_lu": grab(r"LRA:\s+(-?[\d.]+) LU"),
        "true_peak_db": grab(r"Peak:\s+(-?[\d.]+) dBFS"),
    }
    if values["integrated_lufs"] is None:
        die(f"could not measure {path}. ffmpeg said:\n{text[-600:]}")
    return values


def run_measure(paths: list) -> int:
    say(f"{'file':40s} {'loudness':>10s} {'range':>8s} {'true peak':>10s}")
    for path in paths:
        if not Path(path).is_file():
            die(f"file not found: {path}")
        m = measure(path)
        peak = f"{m['true_peak_db']:.1f} dB" if m["true_peak_db"] is not None else "n/a"
        say(f"{Path(path).name[:40]:40s} {m['integrated_lufs']:6.1f} LUFS {m['loudness_range_lu']:5.1f} LU {peak:>10s}")
    return 0


def run_check() -> int:
    ffmpeg = find_tool("ffmpeg")
    features = ffmpeg_features(ffmpeg)
    ok = True
    say(f"ffmpeg   {ffmpeg}")
    say(f"         {features['version']}")
    for name in REQUIRED_FILTERS:
        have = name in features["filters"]
        ok = ok and have
        say(f"  {'ok     ' if have else 'MISSING'}  filter {name}")
    if "dynaudnorm" in features["filters"]:
        ok = ok and features["leveler_ok"]
        say(f"  {'ok     ' if features['leveler_ok'] else 'TOO OLD'}  leveler options (dynaudnorm overlap and threshold)")
    for name in OPTIONAL_FILTERS:
        have = name in features["filters"]
        say(f"  {'ok     ' if have else 'absent '}  filter {name} (optional)")
    for name, why in (("rtmp", "needed for YouTube and most platforms"), ("rtmps", "needed for X and secure YouTube"),
                      ("srt", "optional, for SRT input")):
        have = name in features["protocols"]
        if name == "rtmp":
            ok = ok and have
        say(f"  {'ok     ' if have else 'absent '}  protocol {name} ({why})")
    model = default_model_path()
    if model.is_file():
        say(f"  ok       neural noise model at {model}")
    else:
        say("  absent   neural noise model. Run `stream-leveler fetch-model` for the best noise removal.")
    say("")
    say("Ready." if ok else "Not ready: this ffmpeg build is missing something required. Install a current ffmpeg.")
    return 0 if ok else 1


def fetch_model(force: bool = False, quiet: bool = False) -> bool:
    """Download the neural noise model and check it. Returns True if it is in place."""
    target = default_model_path()
    if target.is_file() and not force:
        if hashlib.sha256(target.read_bytes()).hexdigest() == MODEL_SHA256:
            if not quiet:
                say(f"Already have it: {target}")
            return True
        say("Existing model file does not match the expected checksum. Downloading again.")
    if not quiet:
        say(f"Downloading {MODEL_URL}")
    request = urllib.request.Request(MODEL_URL, headers={"User-Agent": f"stream-leveler/{__version__}"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = response.read()
    except OSError as error:
        say(f"Download failed: {error}")
        return False
    digest = hashlib.sha256(data).hexdigest()
    if digest != MODEL_SHA256:
        say(f"Checksum mismatch, file not saved (expected {MODEL_SHA256}, got {digest}).")
        return False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    except OSError as error:
        say(f"Could not save the model: {error}")
        return False
    say(f"Saved: {target}")
    return True


def run_fetch_model(force: bool = False) -> int:
    return 0 if fetch_model(force) else 1


# --------------------------------------------------------------------------
# command line
# --------------------------------------------------------------------------

def load_config(path: str) -> dict:
    try:
        import tomllib
    except ImportError:
        die("--config needs Python 3.11 or newer. Use command line options instead.")
    try:
        with open(path, "rb") as handle:
            return tomllib.load(handle)
    except FileNotFoundError:
        die(f"config file not found: {path}")
    except tomllib.TOMLDecodeError as error:
        die(f"config file {path} is not valid TOML: {error}")


def add_audio_options(parser: argparse.ArgumentParser):
    group = parser.add_argument_group("audio")
    group.add_argument("--target", type=float, metavar="LUFS",
                       help="loudness to aim for (default -16; use -14 to match YouTube's reference level)")
    group.add_argument("--ceiling", type=float, metavar="DB", help="peak ceiling in dB (default -1.5)")
    group.add_argument("--denoise", choices=("auto", "rnn", "fft", "off"),
                       help="noise removal: rnn = neural, fft = basic, auto = neural if the model is installed")
    group.add_argument("--rnn-model", metavar="PATH", help="use this .rnnn model file instead of the default one")
    group.add_argument("--no-level", action="store_true", help="turn off speaker leveling (keep noise removal and limiter)")
    group.add_argument("--max-boost", type=float, metavar="DB",
                       help="most gain the leveler may add to a quiet speaker (default 30)")


def audio_from(args, config: dict) -> Audio:
    def pick(cli, key, default):
        if cli is not None:
            return cli
        return config.get(key, default)

    audio = Audio()
    audio.target_lufs = float(pick(args.target, "target_lufs", audio.target_lufs))
    audio.ceiling_db = float(pick(args.ceiling, "ceiling_db", audio.ceiling_db))
    audio.denoise = str(pick(args.denoise, "denoise", audio.denoise))
    audio.rnn_model = pick(args.rnn_model, "rnn_model", None)
    audio.max_boost_db = float(pick(args.max_boost, "max_boost_db", audio.max_boost_db))
    audio.level = not args.no_level and bool(config.get("level", True))
    if audio.denoise not in ("auto", "rnn", "fft", "off"):
        die(f"denoise must be auto, rnn, fft or off (got {audio.denoise!r}).")
    if not -40 <= audio.target_lufs <= -8:
        die("--target should be between -40 and -8 LUFS.")
    if not -12 <= audio.ceiling_db <= 0:
        die("--ceiling should be between -12 and 0 dB.")
    return audio


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stream-leveler",
        description="Clean up and level the audio of a live stream in real time. Video is passed through untouched.",
    )
    parser.add_argument("--version", action="version", version=f"stream-leveler {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="command")

    sub.add_parser("check", help="check that ffmpeg has everything needed")

    fetch = sub.add_parser("fetch-model", help="download the neural noise model (one time, about 300 KB)")
    fetch.add_argument("--force", action="store_true", help="download again even if it is already there")

    file_cmd = sub.add_parser("file", help="process a recording with the same chain the live relay uses")
    file_cmd.add_argument("input")
    file_cmd.add_argument("output")
    file_cmd.add_argument("--overwrite", action="store_true", help="replace the output file if it exists")
    file_cmd.add_argument("--config", metavar="FILE", help="read audio settings from a TOML file")
    add_audio_options(file_cmd)

    meas = sub.add_parser("measure", help="print loudness, loudness range and true peak of one or more files")
    meas.add_argument("files", nargs="+")

    relay = sub.add_parser("relay", help="run the live relay")
    relay.add_argument("--in", dest="input", metavar="URL",
                       help=f"where to receive the stream (default {DEFAULT_INPUT})")
    relay.add_argument("--no-listen", action="store_true",
                       help="connect out to --in as a client instead of listening on it")
    relay.add_argument("--out", dest="outputs", action="append", metavar="URL",
                       help="destination URL including the stream key; repeat for several. ${NAME} reads an environment variable")
    relay.add_argument("--record-dir", metavar="DIR", help="also save the processed stream here as an .mkv file")
    relay.add_argument("--audio-bitrate", type=int, metavar="KBPS", help="AAC bitrate for the outgoing audio (default 128)")
    relay.add_argument("--once", action="store_true", help="quit when the stream ends instead of waiting for the next one")
    relay.add_argument("--allow-any-key", action="store_true",
                       help="accept a sender even if its app name or stream key does not match --in")
    relay.add_argument("--status-every", type=float, metavar="SECONDS", default=30.0,
                       help="how often to print a status line while live (0 = never, default 30)")
    relay.add_argument("--dry-run", action="store_true", help="print the ffmpeg command (keys hidden) and quit")
    relay.add_argument("--config", metavar="FILE", help="read settings from a TOML file")
    add_audio_options(relay)
    return parser


def main(argv: list | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 2
    if args.command == "check":
        return run_check()
    if args.command == "fetch-model":
        return run_fetch_model(args.force)
    if args.command == "measure":
        return run_measure(args.files)

    config = load_config(args.config) if getattr(args, "config", None) else {}
    audio = audio_from(args, config)

    if args.command == "file":
        return run_file(args.input, args.output, audio, args.overwrite)

    if args.command == "relay":
        outputs = args.outputs if args.outputs else config.get("outputs", [])
        if isinstance(outputs, str):
            outputs = [outputs]
        relay = Relay(
            input=expand_env(str(args.input or config.get("input", DEFAULT_INPUT))),
            listen=not args.no_listen and bool(config.get("listen", True)),
            outputs=[expand_env(str(url)) for url in outputs],
            record_dir=args.record_dir or config.get("record_dir"),
            audio_bitrate_k=int(args.audio_bitrate or config.get("audio_bitrate", 128)),
            once=args.once,
            allow_any_key=args.allow_any_key or bool(config.get("allow_any_key", False)),
        )
        return run_relay(relay, audio, dry_run=args.dry_run, status_every=args.status_every)

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
