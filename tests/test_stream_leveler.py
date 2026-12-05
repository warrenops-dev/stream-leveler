"""Tests for stream-leveler.

Run with:  python -m unittest discover -s tests -v

They need ffmpeg on PATH. The speech and loopback tests also need an ffmpeg
built with the `flite` text-to-speech source, and are skipped without it. The
loopback tests push a real RTMP stream through the relay on 127.0.0.1 and take
about a minute in total.
"""
from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# Keep the downloaded noise model inside the project folder, not the home folder.
os.environ.setdefault("STREAM_LEVELER_HOME", str(ROOT / ".cache"))

import fixture  # noqa: E402
import stream_leveler as sl  # noqa: E402

HAVE_FFMPEG = shutil.which("ffmpeg") is not None
HAVE_FLITE = HAVE_FFMPEG and fixture.have_flite()
FAKE_KEY = "test-KEY-do-not-print-0123456789"


def average(values):
    return sum(values) / len(values)


def speaker_levels(path: Path, marks: list, until: float | None = None) -> tuple[float, float]:
    """Average loudness of the loud speaker's turns and of the quiet speaker's turns."""
    loud, quiet = [], []
    for mark in marks:
        if until is not None and mark["end"] > until:
            continue
        value = sl.measure(str(path), mark["start"], mark["end"])["integrated_lufs"]
        (loud if mark["who"] == "loud" else quiet).append(value)
    return average(loud), average(quiet)


def gap_noise(path: Path, marks: list) -> float:
    """Average level in the pauses between turns."""
    return average([fixture.rms_db(path, a["end"] + 0.03, b["start"] - 0.03) for a, b in zip(marks, marks[1:])])


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Collector:
    """Collects a process's output lines on a thread."""

    def __init__(self, proc):
        self.lines = []
        self.thread = threading.Thread(target=self._read, args=(proc,), daemon=True)
        self.thread.start()

    def _read(self, proc):
        for line in proc.stdout:
            self.lines.append(line.rstrip())

    def text(self) -> str:
        return "\n".join(self.lines)

    def wait_for(self, phrase: str, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if phrase in self.text():
                return True
            time.sleep(0.1)
        return False


class UnitTests(unittest.TestCase):
    def test_stream_keys_are_redacted(self):
        urls = [
            "rtmps://a.rtmps.youtube.com/live2/abcd-efgh-ijkl-mnop",
            "srt://0.0.0.0:9000?mode=listener&passphrase=correct-horse-battery",
        ]
        redact = sl.make_redactor(urls)
        line = "Failed to open rtmps://a.rtmps.youtube.com/live2/abcd-efgh-ijkl-mnop (correct-horse-battery)"
        cleaned = redact(line)
        self.assertNotIn("abcd-efgh-ijkl-mnop", cleaned)
        self.assertNotIn("correct-horse-battery", cleaned)
        self.assertIn("a.rtmps.youtube.com/live2/***", cleaned)

    def test_short_words_are_not_redacted(self):
        # The default local key is "in"; hiding it would mangle every log line.
        redact = sl.make_redactor(["rtmp://127.0.0.1:1935/live/in", "srt://0.0.0.0:9000?mode=listener"])
        self.assertEqual(redact("listening in mode=listener"), "listening in mode=listener")

    def test_chain_has_each_stage(self):
        chain = sl.build_chain(sl.Audio(target_lufs=-14), "fft", None)
        for stage in ("highpass", "afftdn", "dynaudnorm", "acompressor", "volume", "alimiter"):
            self.assertIn(stage, chain)
        off = sl.build_chain(sl.Audio(level=False), "off", None)
        self.assertNotIn("dynaudnorm", off)
        self.assertNotIn("afftdn", off)
        self.assertIn("alimiter", off)

    def test_target_moves_the_gain(self):
        quiet = sl.build_chain(sl.Audio(target_lufs=-20), "off", None)
        loud = sl.build_chain(sl.Audio(target_lufs=-14), "off", None)
        gain = lambda chain: float(chain.split("volume=")[1].split("dB")[0])
        self.assertAlmostEqual(gain(loud) - gain(quiet), 6.0, places=1)

    def test_model_path_is_quoted_for_ffmpeg(self):
        quoted = sl.quote_filter_path(Path("some folder") / "std.rnnn")
        self.assertTrue(quoted.startswith("'") and quoted.endswith("'"))
        self.assertNotIn("\\\\", quoted)
        inner = quoted[1:-1]
        self.assertNotIn("\\", inner.replace("\\:", ""))

    def test_relay_command(self):
        def relay(outputs, record=None):
            return sl.Relay(input=sl.DEFAULT_INPUT, listen=True, outputs=outputs, record_dir=record,
                            audio_bitrate_k=128, once=False, allow_any_key=False)

        one = sl.build_relay_cmd("ffmpeg", relay(["rtmp://x/live/aaaaaaaa"]), "anull", None)
        self.assertIn("-listen", one)
        self.assertEqual(one[one.index("-c:v") + 1], "copy")
        self.assertEqual(one[one.index("-filter_complex") + 1], "[0:a:0]anull[a0]")
        self.assertEqual(one[-1], "rtmp://x/live/aaaaaaaa")

        # Two destinations and a recording: audio is processed once and split three ways.
        three = sl.build_relay_cmd("ffmpeg", relay(["rtmp://x/live/aaaaaaaa", "rtmp://y/live/bbbbbbbb"]),
                                   "anull", Path("rec") / "a.mkv")
        self.assertEqual(three[three.index("-filter_complex") + 1], "[0:a:0]anull,asplit=3[a0][a1][a2]")
        self.assertEqual(three.count("copy"), 3, "video must be copied, never re-encoded, on every output")
        self.assertEqual(three.count("flv"), 2)
        self.assertEqual(three.count("matroska"), 1)

    def test_srt_listen_adds_listener_mode(self):
        opts, url = sl.prepare_input("srt://0.0.0.0:9000?passphrase=correct-horse-battery", True)
        self.assertEqual(opts, [])
        self.assertIn("mode=listener", url)

    def test_env_expansion(self):
        os.environ["SL_TEST_KEY"] = "from-the-environment"
        self.assertEqual(sl.expand_env("rtmp://x/live/${SL_TEST_KEY}"), "rtmp://x/live/from-the-environment")
        with self.assertRaises(SystemExit):
            sl.expand_env("rtmp://x/live/${SL_TEST_KEY_THAT_IS_NOT_SET}")


@unittest.skipUnless(HAVE_FLITE, "needs an ffmpeg with the flite speech source")
class SpeechTests(unittest.TestCase):
    """Process the two-speaker recording as a file and measure the result."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="stream-leveler-test-"))
        cls.before, cls.marks = fixture.build_speech(cls.tmp)

    @classmethod
    def tearDownClass(cls):
        if os.environ.get("STREAM_LEVELER_KEEP_TMP"):
            print(f"kept {cls.tmp}")
        else:
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def process(self, name: str, *options: str) -> Path:
        out = self.tmp / name
        code = sl.main(["file", str(self.before), str(out), "--overwrite", *options])
        self.assertEqual(code, 0)
        return out

    def test_speakers_are_leveled(self):
        loud, quiet = speaker_levels(self.before, self.marks)
        self.assertGreater(loud - quiet, 10, "the fixture should start with a big gap between speakers")
        after = self.process("leveled.wav", "--denoise", "fft")
        loud, quiet = speaker_levels(after, self.marks)
        self.assertLess(abs(loud - quiet), 3.0, f"speakers still {loud - quiet:.1f} LU apart")

    def test_loudness_target_and_ceiling(self):
        for target in (-16.0, -14.0):
            after = self.process(f"target{int(-target)}.wav", "--denoise", "fft", "--target", str(target))
            result = sl.measure(str(after))
            self.assertAlmostEqual(result["integrated_lufs"], target, delta=2.5)
            self.assertLessEqual(result["true_peak_db"], -1.0)

    def test_leveling_can_be_turned_off(self):
        after = self.process("nolevel.wav", "--denoise", "off", "--no-level")
        loud, quiet = speaker_levels(after, self.marks)
        self.assertGreater(loud - quiet, 10)

    def test_noise_is_reduced(self):
        speech = lambda path: average(speaker_levels(path, self.marks))
        before_snr = speech(self.before) - gap_noise(self.before, self.marks)
        basic = self.process("fft.wav", "--denoise", "fft")
        basic_snr = speech(basic) - gap_noise(basic, self.marks)
        self.assertGreater(basic_snr - before_snr, 3.0)
        if not sl.default_model_path().is_file():
            self.skipTest("neural model not installed; run `stream-leveler fetch-model` to test it")
        neural = self.process("rnn.wav", "--denoise", "rnn")
        neural_snr = speech(neural) - gap_noise(neural, self.marks)
        self.assertGreater(neural_snr - before_snr, 12.0)


@unittest.skipUnless(HAVE_FLITE, "needs an ffmpeg with the flite speech source")
class LoopbackTests(unittest.TestCase):
    """Send a real stream through the relay into a stand-in for the platform."""

    CLIP_SECONDS = 26.0

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="stream-leveler-loop-"))
        cls.before, cls.marks = fixture.build_speech(cls.tmp)
        cls.video = fixture.build_video(cls.tmp, cls.before, cls.CLIP_SECONDS)
        cls.short = fixture.build_video(cls.tmp, cls.before, 6.0, name="short.mp4")

    @classmethod
    def tearDownClass(cls):
        if os.environ.get("STREAM_LEVELER_KEEP_TMP"):
            print(f"kept {cls.tmp}")
        else:
            shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.procs = []

    def tearDown(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)
            for pipe in (proc.stdout, proc.stderr, proc.stdin):
                if pipe:
                    pipe.close()

    def spawn(self, args, **kwargs):
        proc = subprocess.Popen(args, **kwargs)
        self.procs.append(proc)
        return proc

    def start_sink(self, url: str, out: Path, fmt: list | None = None):
        """A stand-in for YouTube: accept one incoming stream and save exactly what arrives."""
        listen = ["-listen", "1"] if url.startswith("rtmp") else []
        return self.spawn(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", *listen, *(fmt or []), "-i", url, "-c", "copy", "-y", str(out)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def start_relay(self, *options: str):
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        proc = self.spawn(
            [sys.executable, str(ROOT / "stream_leveler.py"), "relay", "--status-every", "5", *options],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", creationflags=flags,
        )
        return proc, Collector(proc)

    def interrupt(self, proc):
        proc.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)

    def push(self, source: Path, url: str, fmt: str = "flv", tries: int = 6) -> int:
        """Play a file out in real time, like a streaming encoder would."""
        code = 1
        for _ in range(tries):
            started = time.monotonic()
            code = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-re", "-i", str(source), "-c", "copy", "-f", fmt, url],
                capture_output=True,
            ).returncode
            if code == 0 or time.monotonic() - started > 3:
                break
            time.sleep(1.0)  # the relay was not listening yet
        return code

    def test_rtmp_stream_goes_through_clean(self):
        in_port, out_port = free_port(), free_port()
        sink_file = self.tmp / "sink.flv"
        records = self.tmp / "records"
        sink = self.start_sink(f"rtmp://127.0.0.1:{out_port}/live/{FAKE_KEY}", sink_file)
        relay, log = self.start_relay(
            "--once", "--in", f"rtmp://127.0.0.1:{in_port}/live/in",
            "--out", f"rtmp://127.0.0.1:{out_port}/live/{FAKE_KEY}",
            "--record-dir", str(records), "--denoise", "auto",
        )
        self.assertTrue(log.wait_for("Waiting for your streaming software", 20), log.text())
        time.sleep(1.0)
        self.assertEqual(self.push(self.video, f"rtmp://127.0.0.1:{in_port}/live/in"), 0, log.text())
        self.assertEqual(relay.wait(timeout=40), 0, log.text())
        try:
            sink.wait(timeout=20)
        except subprocess.TimeoutExpired:
            sink.kill()

        output = log.text()
        self.assertIn("Encoder connected", output)
        self.assertNotIn(FAKE_KEY, output, "the stream key leaked into the log")
        self.assertIn("/live/***", output)

        # Video must arrive as sent: same codec, and nearly every packet.
        sent, got = fixture.stream_info(self.video), fixture.stream_info(sink_file)
        self.assertEqual(got["video"]["codec_name"], sent["video"]["codec_name"])
        sent_packets, got_packets = int(sent["video"]["nb_read_packets"]), int(got["video"]["nb_read_packets"])
        # The last moments can be cut off when the sender hangs up, so allow a second and a half.
        self.assertGreaterEqual(got_packets, sent_packets - 45, f"{got_packets} of {sent_packets} video packets arrived")
        self.assertLessEqual(got_packets, sent_packets)
        self.assertEqual(got["audio"]["codec_name"], "aac")
        self.assertEqual(int(got["audio"]["sample_rate"]), 48000)

        # Audio must be leveled.
        until = self.CLIP_SECONDS - 0.5
        loud, quiet = speaker_levels(self.video, self.marks, until)
        self.assertGreater(loud - quiet, 10)
        loud, quiet = speaker_levels(sink_file, self.marks, until)
        self.assertLess(abs(loud - quiet), 3.0, f"speakers still {loud - quiet:.1f} LU apart after the relay")

        # Sound and picture must stay in step. Measure how far the sound moved,
        # then take off how far the picture moved, and what is left is the drift.
        sound_moved = fixture.audio_lag(self.video, sink_file)
        picture_moved = float(got["video"]["start_time"]) - float(sent["video"]["start_time"])
        drift = sound_moved - picture_moved
        self.assertLess(abs(drift), 0.05, f"audio moved by {drift * 1000:.0f} ms against the video")

        # The local recording holds the same processed stream.
        saved = list(records.glob("*.mkv"))
        self.assertEqual(len(saved), 1)
        recorded = fixture.stream_info(saved[0])
        self.assertIn("video", recorded)
        self.assertIn("audio", recorded)

    def test_wrong_stream_key_is_rejected(self):
        in_port, out_port = free_port(), free_port()
        sink_file = self.tmp / "sink-rejected.flv"
        self.start_sink(f"rtmp://127.0.0.1:{out_port}/live/{FAKE_KEY}", sink_file)
        relay, log = self.start_relay(
            "--in", f"rtmp://127.0.0.1:{in_port}/live/the-right-key",
            "--out", f"rtmp://127.0.0.1:{out_port}/live/{FAKE_KEY}", "--denoise", "off",
        )
        self.assertTrue(log.wait_for("Waiting for your streaming software", 20), log.text())
        time.sleep(1.0)
        self.push(self.short, f"rtmp://127.0.0.1:{in_port}/live/a-wrong-key", tries=3)
        self.assertTrue(log.wait_for("Rejected a sender", 15), log.text())
        time.sleep(1.5)
        self.assertFalse(sink_file.exists() and sink_file.stat().st_size > 0, "a rejected sender reached the destination")
        self.assertNotIn("Encoder connected", log.text())
        self.interrupt(relay)
        self.assertEqual(relay.wait(timeout=20), 0, log.text())

    def test_pull_from_an_existing_server(self):
        """--no-listen: the relay connects out to a server that already has the stream."""
        src_port, out_port = free_port(), free_port()
        sink_file = self.tmp / "sink-pull.flv"
        sink = self.start_sink(f"rtmp://127.0.0.1:{out_port}/live/{FAKE_KEY}", sink_file)
        # A stand-in for an RTMP server: ffmpeg serving the clip to whoever connects.
        server = self.spawn(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-re", "-i", str(self.short), "-c", "copy",
             "-f", "flv", "-listen", "1", f"rtmp://127.0.0.1:{src_port}/live/show"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        time.sleep(1.5)
        relay, log = self.start_relay(
            "--once", "--no-listen", "--in", f"rtmp://127.0.0.1:{src_port}/live/show",
            "--out", f"rtmp://127.0.0.1:{out_port}/live/{FAKE_KEY}", "--denoise", "off",
        )
        self.assertEqual(relay.wait(timeout=40), 0, log.text())
        server.wait(timeout=20)
        try:
            sink.wait(timeout=20)
        except subprocess.TimeoutExpired:
            sink.kill()
        got = fixture.stream_info(sink_file)
        self.assertEqual(got["video"]["codec_name"], "h264")
        self.assertGreater(int(got["video"]["nb_read_packets"]), 120)
        self.assertEqual(got["audio"]["codec_name"], "aac")

    @unittest.skipUnless(HAVE_FFMPEG and "srt" in sl.ffmpeg_features("ffmpeg")["protocols"], "ffmpeg has no SRT support")
    def test_srt_input(self):
        in_port, out_port = free_port(), free_port()
        sink_file = self.tmp / "sink-srt.flv"
        sink = self.start_sink(f"rtmp://127.0.0.1:{out_port}/live/{FAKE_KEY}", sink_file)
        phrase = "correct-horse-battery-staple"
        relay, log = self.start_relay(
            "--once", "--in", f"srt://127.0.0.1:{in_port}?passphrase={phrase}",
            "--out", f"rtmp://127.0.0.1:{out_port}/live/{FAKE_KEY}", "--denoise", "off",
        )
        self.assertTrue(log.wait_for("Waiting for your streaming software", 20), log.text())
        time.sleep(1.0)
        code = self.push(self.short, f"srt://127.0.0.1:{in_port}?passphrase={phrase}", fmt="mpegts")
        self.assertEqual(code, 0, log.text())
        self.assertEqual(relay.wait(timeout=40), 0, log.text())
        try:
            sink.wait(timeout=20)
        except subprocess.TimeoutExpired:
            sink.kill()
        self.assertNotIn(phrase, log.text())
        got = fixture.stream_info(sink_file)
        self.assertEqual(got["video"]["codec_name"], "h264")
        self.assertEqual(got["audio"]["codec_name"], "aac")
        self.assertGreater(int(got["video"]["nb_read_packets"]), 120)


if __name__ == "__main__":
    unittest.main()
