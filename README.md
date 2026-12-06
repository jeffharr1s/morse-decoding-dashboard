# Morse Decoding Dashboard

A real-time Morse (CW) decoder and transmitter for Windows. It listens on the
microphone, decodes Morse as it arrives, forces itself to the front the moment
a signal appears, and can send replies as audible Morse through the speakers.

Built for following a live conversation — over a walkie-talkie, a receiver, or
across the room — where you need to read the traffic *as it happens* rather
than after the fact.

![Python](https://img.shields.io/badge/python-3.8+-blue)
![Platform](https://img.shields.io/badge/platform-Windows-lightgrey)

## What it does

**Receive**
- Decodes Morse in real time and adapts to the sender's speed automatically,
  from roughly 10 to 35 WPM, locking on within the first character.
- Pops to the foreground the instant a real signal is detected, even from a
  minimised window and even with "Always on Top" switched off.
- Raises audible alerts on keywords (`SOS`, `MAYDAY`, `CQ`, …) or on raw
  Morse sequences (`...---...`).
- Logs every character, word, and alert to a timestamped CSV with frequency,
  speed, SNR, and confidence.

**Transmit**
- Sends typed or dictated text as a clean sine-wave Morse tone.
- Walks the decoded text pane **one letter at a time, in sync with the audio**,
  with the current letter highlighted and its dot-dash pattern shown, so you
  can follow the message as it actually goes out.
- **Quick Phrases** — one-click canned replies (`OK`, `ROGER`, `PLEASE REPEAT`,
  `OVER`, …). Editable, unlimited, saved between sessions.
- **Match RX** sets your sending speed to the speed of whoever just sent to you.

**Monitor**
- Live frequency, speed, SNR, confidence, and carrier meters.
- A rolling performance graph that keeps running during transmit, so the
  display never goes dead while you are sending.

## Install

Requires Python 3.8+ on Windows.

```bash
pip install numpy sounddevice
```

Optional, for the Dictate button (speech-to-text via Google):

```bash
pip install SpeechRecognition
```

Or run `setup_morse.bat`, which creates a virtual environment in `venv\` and
installs everything. Then launch with `run_morse.bat`.

## Run

```bash
python morse_dashboard.py
```

Click **Start Listening**. Type in the transmit box and press Enter to send
(Shift+Enter for a new line).

## Tuning for your environment

The single most important control is **Squelch**, in the top bar.

| Symptom | Fix |
| --- | --- |
| Random letters appear in silence | Raise squelch a few dB |
| Audible Morse is not decoding | Lower squelch, but not below 12 dB |
| Nothing registers at all | If the frequency reading shows **< 500 Hz**, the loudest tone is below the band. Tones under 500 Hz are ignored on purpose, because that is where voices sit, so ask the sender to use 500–1600 Hz (600–800 is typical). In a room full of talking it can also read < 500 Hz from the voices. |

The frequency meter shows the strongest in-band tone at all times, or
**< 500 Hz** when a clear, loud tone below the band is the loudest thing heard. It reads
**bright** when the gate is open and **dim** when a tone is present but not
passing squelch — that distinction tells you whether to adjust squelch or look
for a different problem entirely.

A dashed line on the performance graph marks the current squelch level against
the green SNR trace. If the SNR peaks are not crossing that line during a
transmission, squelch is too high.

## How the noise rejection works

Ambient room noise trivially defeats a simple amplitude threshold, and the
symptom is distinctive: a stream of `E`, `T`, `I`, and `N` — the one- and
two-symbol characters — filling the screen while nothing is being sent.

Four independent checks have to pass before a tone is accepted:

1. **Absolute floor** — the block must not be near-silence.
2. **Squelch** — peak-vs-band SNR must clear the threshold.
3. **Frequency lock** — the peak must hold one FFT bin for several consecutive
   blocks. This does most of the work: a real tone pins one bin, while noise
   peaks hop across the band every 11 ms. Acquisition is strict; holding an
   already-acquired tone is loose, so FM warble cannot chop a mark in half.
4. **Burst confirmation** — the first character of a burst is held back until a
   second one confirms it. Noise arrives as isolated blips; real traffic
   arrives in runs.

Timing patterns that do not map to a real character are dropped rather than
shown as `?`, and are recorded in the CSV as `char_rejected` for tuning.

## Speed adaptation

Sender speed is estimated by splitting recent mark durations into a short
cluster and a long cluster and reading the dit length off both, rather than
nudging a running average. On a cold start the opening marks are buffered,
the speed is derived from that sample, and the buffered events are then
replayed through the classifier — so the *first* character decodes correctly
instead of being merged into the second.

Speed is re-learned at the start of every burst, so a new sender at a
different speed is picked up immediately.

## Configuration

Alert keywords, quick phrases, squelch, and transmit speed are saved to
`morse_config.json` next to the script. Delete it to return to defaults.

Decode logs are written to `logs\morse_log_<timestamp>.csv`.

## Ideas not yet built

- **Phrase codebook** — map short Morse sequences to full canned sentences, so
  a brief transmission expands into a longer agreed-upon message on the
  receiving end.

## License

MIT
