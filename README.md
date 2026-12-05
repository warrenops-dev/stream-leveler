# stream-leveler

[![tests](https://github.com/warrenops-dev/stream-leveler/actions/workflows/test.yml/badge.svg)](https://github.com/warrenops-dev/stream-leveler/actions/workflows/test.yml)

Clean up the sound of a live stream while it is live.

stream-leveler sits between your streaming software and YouTube, X, or anywhere else that takes RTMP. The picture passes through untouched. The sound gets background noise removed, every speaker brought to the same level, a steady overall loudness, and a limiter so nothing clips.

```
your streaming software ──►  stream-leveler  ──►  YouTube / X / Twitch / ...
 (OBS, a studio app)          (this tool)     └─►  optional local recording
```

**Why.** A live show with several guests on different mics usually has one loud voice, one quiet one, and somebody's room noise. Fixing that afterwards means taking the live video down and posting a second, tidied copy. If the sound is right while it is live, the live video can stay up, with its link, views and comments.

It is one Python file with no dependencies beyond ffmpeg, which does all of the audio work. MIT licensed.

## What it does

1. **Removes background noise** with a neural noise model (RNNoise, the same family OBS uses for its noise suppression filter).
2. **Levels the speakers.** A quiet guest is brought up to match a loud host within a fraction of a second of starting to talk. Pauses are left alone, so hiss is not turned up between sentences.
3. **Holds a loudness target.** -16 LUFS by default, the usual podcast level. Use `--target -14` to match YouTube's reference level.
4. **Limits peaks** at -1.5 dB true peak so nothing clips, including after the platform re-encodes the audio.

The video is copied through bit for bit. It is never re-encoded, so there is no quality loss and very little CPU use.

## What it does not do

- It works on the mixed feed. It cannot separate two people talking at the same moment, so it cannot level them against each other while they overlap.
- It cannot make a bad microphone sound like a good one. It removes steady noise and evens out volume; it does not remove echo from a bare room or repair a clipped mic.
- It does not edit. No cutting dead air, no intros, no captions.

## Measured results

The test suite builds a recording of two synthetic voices, one about 14 LU quieter than the other, over hiss and mains hum. Sent as a live RTMP stream through the relay on one machine:

| | Sent | Arrived |
|---|---|---|
| Loud speaker | -28.3 LUFS | -15.9 LUFS |
| Quiet speaker | -42.2 LUFS | -16.2 LUFS |
| Gap between the two | 13.9 LU | 0.3 LU |
| Overall loudness | -29.1 LUFS | -16.2 LUFS |
| True peak | -13.8 dB | -2.3 dB |
| Video packets | 1,410 | 1,410 |

Other measurements from the same recording:

- **Noise.** In the pauses, the quiet speaker sat 11 dB above the hiss before and 42 dB above it after.
- **Added delay.** About 0.6 seconds more than sending direct (0.60 to 0.66 s across four runs). Live platforms already run many seconds behind, so viewers will not notice.
- **Sound against picture.** The audio lands about 15 ms late against the video, which is under half a frame at 30 fps.

Those numbers come from synthetic voices on a local loopback. On real voices, an excerpt of just under nine minutes from a multi-guest live show, run through the same chain as a file:

| | Before | After |
|---|---|---|
| Overall loudness | -24.0 LUFS | -16.4 LUFS |
| Loudness range | 5.9 LU | 2.2 LU |
| True peak | -1.9 dB | -1.6 dB |

Numbers are not ears. See [Status](#status) for what has and has not been tested, and try it on one of your own recordings before trusting it with a show.

## What you need

- **ffmpeg**, a current version, on your PATH. [Download](https://ffmpeg.org/download.html), or `winget install ffmpeg`, `brew install ffmpeg`, `apt install ffmpeg`.
- **Python 3.9 or newer** (3.11 or newer if you want to use a config file). No Python packages are needed.

## Quick start

```
git clone https://github.com/warrenops-dev/stream-leveler
cd stream-leveler
python stream_leveler.py check
```

`check` tells you whether your ffmpeg has everything needed.

If you would rather have a `stream-leveler` command than run the file directly, install it with `pipx install git+https://github.com/warrenops-dev/stream-leveler`.

### 1. Try it on a recording first

This runs a file through exactly the same audio chain the live relay uses:

```
python stream_leveler.py file old-episode.mp4 cleaned.mp4
python stream_leveler.py measure old-episode.mp4 cleaned.mp4
```

Listen to `cleaned.mp4`. If you like what you hear, go live.

### 2. Go live

Start the relay with the stream address and key your platform gives you:

```
python stream_leveler.py relay --out "rtmps://a.rtmps.youtube.com/live2/YOUR-STREAM-KEY"
```

Then, in your streaming software, choose a custom RTMP destination and enter:

| Setting | Value |
|---|---|
| Server | `rtmp://127.0.0.1:1935/live` |
| Stream key | `in` |

Start streaming as usual. The relay prints `Encoder connected` and the cleaned stream goes out. When you stop streaming, the relay waits for the next one. Ctrl+C quits.

The first run downloads the noise model (about 300 KB, from a pinned address, checked against a pinned checksum). If you are offline it falls back to a simpler noise filter and says so.

### Several destinations, and a local copy

```
python stream_leveler.py relay --out "rtmps://a.rtmps.youtube.com/live2/YOUTUBE-KEY" --out "rtmps://your-x-ingest-address/x/X-KEY" --record-dir recordings
```

Every destination gets the same processed sound. `--record-dir` also saves the processed stream as an `.mkv` file, so a clean copy exists the moment the show ends.

## Keeping stream keys private

- Keys are never printed. In every line the relay prints, including ffmpeg's own errors, a key shows as `***`.
- `--dry-run` prints the full ffmpeg command that would run, with keys hidden, so you can see exactly what it does.
- You can keep keys out of your command history by using an environment variable: `--out 'rtmps://a.rtmps.youtube.com/live2/${YOUTUBE_STREAM_KEY}'`. Use single quotes in PowerShell, bash and zsh (double quotes in cmd) so that stream-leveler, not the shell, fills it in.
- Or put your settings in a config file: copy `stream-leveler.example.toml` to `stream-leveler.toml` (already in `.gitignore`) and run `python stream_leveler.py relay --config stream-leveler.toml`.

## Where to run it

**On the same computer as your streaming software** (OBS, vMix and similar). This is the default. The relay listens only on `127.0.0.1`, so nothing is exposed to the network.

**On a server**, if you use a browser-based studio (StreamYard, Riverside, Restream and similar). Those send the stream from their own servers, so the relay has to run somewhere they can reach.

### Running it on a server

Listen on a public address and use a long random stream key:

```
python stream_leveler.py relay --in "rtmp://0.0.0.0:1935/live/a-long-random-key" --out "..."
```

Know the limits before you do this:

- **RTMP has no real login.** stream-leveler drops any sender whose address or stream key does not match `--in`, before anything is forwarded, but treat that as a best-effort check. RTMP is also unencrypted, so the key travels in the clear.
- **SRT with a passphrase is the better choice** if your software can send SRT. It is encrypted and the passphrase is enforced by the protocol: `--in "srt://0.0.0.0:9000?passphrase=at-least-ten-characters"`.
- Open only the one port in your firewall, and only while you are live.
- If you already run an RTMP server (nginx-rtmp, MediaMTX), let it handle logins and have stream-leveler pull from it: `--no-listen --in rtmp://127.0.0.1/live/show`.

## If something goes wrong mid-show

Point your streaming software straight back at the platform's own address and key, and start streaming again. The relay is then out of the path. Keep those details somewhere you can reach quickly.

## Settings

| Option | Default | What it does |
|---|---|---|
| `--in URL` | `rtmp://127.0.0.1:1935/live/in` | Where to receive the stream. `rtmp://` or `srt://`. |
| `--no-listen` | off | Connect out to `--in` instead of listening on it. |
| `--out URL` | none | A destination, key included. Repeat for several. |
| `--record-dir DIR` | off | Also save the processed stream as `.mkv`. |
| `--target LUFS` | `-16` | Loudness to aim for. |
| `--ceiling DB` | `-1.5` | Peak ceiling. |
| `--denoise MODE` | `auto` | `rnn` neural, `fft` basic, `off`, or `auto` (neural, falling back to basic). |
| `--rnn-model PATH` | the downloaded model | Use a different `.rnnn` noise model. |
| `--no-level` | off | Keep noise removal and the limiter, skip speaker leveling. |
| `--max-boost DB` | `30` | The most gain the leveler may add to a quiet speaker. |
| `--audio-bitrate KBPS` | `128` | AAC bitrate of the outgoing audio. |
| `--once` | off | Quit when the stream ends instead of waiting for the next. |
| `--allow-any-key` | off | Accept a sender even if its stream key does not match `--in`. |
| `--dry-run` | off | Print the ffmpeg command and quit. |

The audio options also work with the `file` command.

## How it works

The relay runs one ffmpeg process. Video packets are copied from input to output. Audio goes through this chain, then is encoded once per destination:

| Stage | ffmpeg filter | Purpose |
|---|---|---|
| High-pass at 80 Hz | `highpass` | Removes rumble and mains hum below the voice. |
| Noise removal | `arnndn` (or `afftdn`) | Removes steady background noise. |
| Leveler | `dynaudnorm` | Short overlapping frames with a small smoothing window, so a speaker change is followed quickly. Frames below a threshold are treated as pauses and left alone. |
| Compressor | `acompressor` | 3:1 above -20 dB, to tame peaks inside a voice. |
| Gain to target | `volume` | Brings the result to the loudness target. |
| Limiter | `alimiter` at 4x the sample rate | Hard ceiling. Run oversampled and slightly under the ceiling so peaks between samples stay under it too. |

Around ffmpeg, the Python wrapper builds the command, restarts it when a stream ends or drops, rejects senders with the wrong key, and hides keys in everything it prints. Run `relay --dry-run` to see the exact command.

Processing audio this way takes little CPU. On the development laptop the full chain ran about 60 times faster than real time.

## Status

Version 0.1. What has been tested, each time on a single machine (Windows 11 with ffmpeg 9.0 during development, and Ubuntu with ffmpeg 8.0 on every push):

- A live RTMP stream through the relay into a stand-in destination: video arrives intact, speakers are leveled, sound stays in step with picture.
- SRT input with a passphrase.
- Pull mode (`--no-listen`).
- A sender with the wrong stream key is dropped and nothing reaches the destination.
- The relay waits for a sender for at least 100 seconds without restarting (checked by hand on Windows, not part of the test suite).

What has **not** been tested yet:

- The result judged by ear. Everything above is measured, on synthetic voices and on one excerpt of a real show. Nobody has yet listened critically to the output.
- OBS or any browser-based studio as the sender. The tests use ffmpeg as the sender.
- The real YouTube or X ingest servers.
- A show-length run of several hours.

Known limits:

- If one destination fails, ffmpeg stops and the relay starts again, which interrupts the other destinations for a few seconds.
- When your streaming software disconnects, the outgoing streams end. The relay then waits for it to come back.
- Speakers are leveled on the mixed feed. Leveling each speaker separately, before the mix, would be better and needs each speaker on their own track.

## Tests

```
python -m unittest discover -s tests -v
```

Takes about a minute. The tests generate their own recording with ffmpeg, push it through the relay as a real RTMP stream on `127.0.0.1`, and measure what arrives. The speech tests need an ffmpeg built with the `flite` text-to-speech source and are skipped without it.

## Credits

- [ffmpeg](https://ffmpeg.org) does all of the audio and video work. It is not bundled; you install it yourself.
- The noise model is the stock [RNNoise](https://github.com/xiph/rnnoise) model (Xiph.Org, BSD 3-Clause), in the format ffmpeg reads, from [richardpl/arnndn-models](https://github.com/richardpl/arnndn-models). It is downloaded on first use and is not part of this repository.

## License

MIT. See [LICENSE](LICENSE).
