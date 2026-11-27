"""Round-trip test: synthesize each phrase code as CW audio, decode it with the
real ToneDetector/MorseDecoder, and check that PhraseBook recovers the code.

Uses a synthetic clean-ish signal (sine tone, additive white noise), so it
measures timing and classification, not real radio conditions.  Real
walkie-talkie audio still needs a manual test.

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


def main():
    book = PhraseBook(os.path.join(ROOT, "phrasebook.json"))
    entries = [e for c in book.categories for e in c["entries"]]
    print(f"{book.count} codes, speeds {SPEEDS} WPM, squelch {SQUELCH_DB} dB")

    t0 = time.time()
    ok, fails = 0, []
    for wpm in SPEEDS:
        for e in entries:
            got = decode_words(cw(e["code"], wpm=wpm))
            hit = book.match(got) if got else None
            if hit and hit[0]["code"] == e["code"]:
                ok += 1
            else:
                fails.append((wpm, e["code"], got))
    total = len(entries) * len(SPEEDS)
    print(f"CODES:   {ok}/{total} recovered  ({time.time() - t0:.0f}s)")
    for wpm, code, got in fails[:20]:
        print(f"   FAIL {wpm:>2} WPM  {code:<4} decoded={got}")

    full_ok, full_fail = 0, []
    for c in book.categories:
        e = c["entries"][0]
        got = decode_words(cw(e["phrase"]))
        if " ".join(got) == e["phrase"]:
            full_ok += 1
        else:
            full_fail.append((e["phrase"], " ".join(got)))
    print(f"PHRASES: {full_ok}/{len(book.categories)} full phrases decoded verbatim")
    for want, got in full_fail:
        print(f"   want {want!r}\n   got  {got!r}")


if __name__ == "__main__":
    main()
