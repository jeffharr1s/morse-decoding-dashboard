"""Round-trip test: synthesize each phrase code as CW audio, decode it with the
real ToneDetector/MorseDecoder, and check that PhraseBook recovers the code.

Runs every check three times:
  CLEAN  a synthetic sine tone with additive white noise.
  ROOM   the same tone as heard from a speaker by a mic: each element keeps
         ringing and fades after it is keyed off (fade rate measured from a
         real recording).  This is the pass that catches a gate holding open
         on the ring-out and erasing the gaps between elements.
  ECHO   random reverb carrying as much energy as the direct sound.  Harsh on
         purpose, and NOT expected to pass fully: some draws leave no gap to
         find.  It shows how far the ROOM score is from a bad room.
None is a real radio; walkie-talkie audio still needs a manual test.

Usage:
    python tools/roundtrip_test.py
"""
import os
import sys
import time

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from morse_dashboard import (PhraseBook, ToneDetector, MorseDecoder,  # noqa: E402
                             SAMPLE_RATE, BLOCK_SIZE, TEXT_TO_MORSE)

SPEEDS = (15, 25)
SQUELCH_DB = 14.0
rng = np.random.default_rng(4)
echo_rng = np.random.default_rng(7)
# Speaker -> room -> mic ring-out, measured from a real recording on a desk:
# after each tone stops it fades -5, -12, -15, -17, -24 dB over the next five
# 11.6 ms blocks.  A constant 0.41 dB/ms fade gives -5, -9, -14, -19, -24.
RING_DB_PER_MS = 0.41


def cw(text, wpm=20, freq=700.0, amp=0.3, nsd=0.01):
    dit = 1.2 / wpm
    parts = [np.zeros(int(0.4 * SAMPLE_RATE))]
    for word in text.upper().split():
        for ch in word:
            code = TEXT_TO_MORSE.get(ch)
            if not code:
                continue
            for sym in code:
                d = dit if sym == "." else 3 * dit
                tt = np.arange(int(d * SAMPLE_RATE)) / SAMPLE_RATE
                parts.append(amp * np.sin(2 * np.pi * freq * tt))
                parts.append(np.zeros(int(dit * SAMPLE_RATE)))
            parts.append(np.zeros(int(2 * dit * SAMPLE_RATE)))
        parts.append(np.zeros(int(4 * dit * SAMPLE_RATE)))
    parts.append(np.zeros(SAMPLE_RATE))
    sig = np.concatenate(parts)
    return (sig + rng.normal(0, nsd, len(sig))).astype(np.float32)


def ringing_cw(text, wpm=20, freq=700.0, amp=0.3, fade_db_per_ms=RING_DB_PER_MS,
               nsd=0.002):
    """CW as heard over the air: each tone keeps ringing after it is keyed
    off, fading at a constant dB/ms, until the next element starts.  The noise
    floor is deliberately low - a loud, clean signal is the case where an
    SNR-based gate holds open on the ring-out and erases the gaps."""
    dit = 1.2 / wpm
    keyed = [np.zeros(int(0.4 * SAMPLE_RATE))]
    for word in text.upper().split():
        for ch in word:
            code = TEXT_TO_MORSE.get(ch)
            if not code:
                continue
            for sym in code:
                d = dit if sym == "." else 3 * dit
                keyed.append(np.ones(int(d * SAMPLE_RATE)))
                keyed.append(np.zeros(int(dit * SAMPLE_RATE)))
            keyed.append(np.zeros(int(2 * dit * SAMPLE_RATE)))
        keyed.append(np.zeros(int(4 * dit * SAMPLE_RATE)))
    keyed.append(np.zeros(SAMPLE_RATE))
    key = np.concatenate(keyed)
    idx = np.arange(len(key))
    last_on = np.maximum.accumulate(np.where(key > 0, idx, -10 * len(key)))
    since_ms = (idx - last_on) * 1000.0 / SAMPLE_RATE
    env = 10.0 ** (-fade_db_per_ms * since_ms / 20.0)
    sig = amp * env * np.sin(2 * np.pi * freq * idx / SAMPLE_RATE)
    return (sig + rng.normal(0, nsd, len(sig))).astype(np.float32)


def echo(sig, energy=1.0, rt60=0.2, nsd=0.002):
    n = int(rt60 * SAMPLE_RATE)
    h = echo_rng.normal(0, 1, n) * np.exp(-6.9 * np.arange(n) / n)
    h *= np.sqrt(energy / np.sum(h ** 2))
    h[0] += 1.0
    size = 1 << (len(sig) + n - 1).bit_length()
    out = np.fft.irfft(np.fft.rfft(sig, size) * np.fft.rfft(h, size),
                       size)[:len(sig)]
    out *= np.abs(sig).max() / np.abs(out).max()
    return (out + echo_rng.normal(0, nsd, len(out))).astype(np.float32)


CHANNELS = {
    "CLEAN": lambda text, wpm: cw(text, wpm=wpm),
    "ROOM": lambda text, wpm: ringing_cw(text, wpm=wpm),
    "ECHO": lambda text, wpm: echo(cw(text, wpm=wpm, nsd=0.0)),
}


# Minimum share recovered, set under the measured scores: (codes, phrases).
FLOOR = {"CLEAN": (0.97, 1.0), "ROOM": (0.97, 1.0), "ECHO": (0.65, 0.5)}


def decode_words(sig):
    """Run the real receive chain and return the decoded words."""
    det = ToneDetector(SQUELCH_DB)
    words, cur = [], []

    def on_char(_morse, text, valid):
        if valid:
            cur.append(text)

    def on_word():
        if cur:
            words.append("".join(cur))
            cur.clear()

    dec = MorseDecoder(lambda s: None, on_char, on_word)
    t, dt = 0.0, BLOCK_SIZE / SAMPLE_RATE
    for i in range(len(sig) // BLOCK_SIZE):
        tone, _, _ = det.process(sig[i * BLOCK_SIZE:(i + 1) * BLOCK_SIZE])
        dec.update(tone, t)
        t += dt
    on_word()
    return words


def run(book, label, make):
    entries = [e for c in book.categories for e in c["entries"]]
    t0 = time.time()
    ok, fails = 0, []
    for wpm in SPEEDS:
        for e in entries:
            got = decode_words(make(e["code"], wpm))
            hit = book.match(got) if got == [e["code"]] else None
            if hit and hit[0]["code"] == e["code"]:
                ok += 1
            else:
                fails.append((wpm, e["code"], got))
    total = len(entries) * len(SPEEDS)
    print(f"{label:<5} CODES:   {ok}/{total} recovered  ({time.time() - t0:.0f}s)")
    for wpm, code, got in fails[:20]:
        print(f"   FAIL {wpm:>2} WPM  {code:<4} decoded={got}")

    full_ok, full_fail = 0, []
    for c in book.categories:
        e = c["entries"][0]
        got = decode_words(make(e["phrase"], 20))
        if " ".join(got) == e["phrase"]:
            full_ok += 1
        else:
            full_fail.append((e["phrase"], " ".join(got)))
    print(f"{label:<5} PHRASES: {full_ok}/{len(book.categories)} "
          f"full phrases decoded verbatim")
    for want, got in full_fail:
        print(f"   want {want!r}\n   got  {got!r}")
    min_codes, min_phrases = FLOOR[label]
    return (ok >= min_codes * total
            and full_ok >= min_phrases * len(book.categories))


def hummed_voice(seconds=60, gain=1.0):
    """A voice whose energy is mostly in its fundamental (humming, a rounded
    vowel): gliding 330-650 Hz pitch, weak harmonics, syllables.  Anything
    decoded from it is a false positive.  The pitch straddles FREQ_MIN on
    purpose: a real noisy room false-triggered at 258-635 Hz, so the part
    above the floor has to be stopped by the switch-on purity rule."""
    t = np.arange(int(seconds * SAMPLE_RATE)) / SAMPLE_RATE
    syl = np.floor(t / 0.3)
    f0 = 330 + 320 * np.abs(np.sin(syl * 2.3)) + 4 * np.sin(29 * t)
    ph = 2 * np.pi * np.cumsum(f0) / SAMPLE_RATE
    v = np.sin(ph) + 0.3 * np.sin(2 * ph + 0.5) + 0.12 * np.sin(3 * ph)
    on = ((t % 0.3) < 0.2) & (syl % 5 != 0)
    return (0.05 * gain * v * on + rng.normal(0, 0.003, len(t))).astype(np.float32)


def below_band_share(freq, seconds=2.0):
    """Share of blocks where the meter's "below the band" flag is set for a
    steady tone at `freq`."""
    t = np.arange(int(seconds * SAMPLE_RATE)) / SAMPLE_RATE
    sig = (0.05 * np.sin(2 * np.pi * freq * t)
           + rng.normal(0, 0.002, len(t))).astype(np.float32)
    det, hits, n = ToneDetector(SQUELCH_DB), 0, len(sig) // BLOCK_SIZE
    for i in range(n):
        det.process(sig[i * BLOCK_SIZE:(i + 1) * BLOCK_SIZE])
        hits += det.below_band
    return hits / n


def main():
    book = PhraseBook(os.path.join(ROOT, "phrasebook.json"))
    print(f"{book.count} codes, speeds {SPEEDS} WPM, squelch {SQUELCH_DB} dB")
    failed = [label for label, make in CHANNELS.items()
              if not run(book, label, make)]
    false = "".join(w for g in (1.0, 0.2) for w in decode_words(hummed_voice(gain=g)))
    print(f"VOICE: {len(false)} false characters in 120 s of hummed voice")
    if false:
        failed.append("VOICE")
    low, high = below_band_share(450), below_band_share(700)
    print(f"BELOW: 450 Hz flagged in {low:.0%} of blocks, 700 Hz in {high:.0%}")
    if low < 0.9 or high > 0:
        failed.append("BELOW")
    if failed:
        raise SystemExit("FAILED: " + ", ".join(failed))


if __name__ == "__main__":
    main()
