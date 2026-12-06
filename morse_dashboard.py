"""
Morse Decoding Dashboard for Windows
=====================================
Listens to the microphone, detects a CW (Morse) tone, decodes it in real time,
raises alerts on keywords or raw Morse sequences, logs every decoded segment
with timestamp / frequency / WPM / SNR, and tracks decode confidence and
signal-to-noise ratio over the session.

Transmitting plays the Morse tone through the speakers and walks the decoded
text pane one letter at a time so you can follow the message as it goes out.

Requirements:
    pip install numpy sounddevice
    pip install SpeechRecognition        (optional, for the Dictate button)

Run:
    python morse_dashboard.py
"""

import csv
import json
import os
import queue
import threading
import time
from collections import deque
from datetime import datetime

import numpy as np
import tkinter as tk
from tkinter import ttk, messagebox

try:
    import sounddevice as sd
except ImportError:
    sd = None

try:
    import speech_recognition as sr
except ImportError:
    sr = None

try:
    import winsound  # Windows alert beep
    HAVE_WINSOUND = True
except ImportError:
    HAVE_WINSOUND = False

try:
    import ctypes  # Windows force-to-foreground
    HAVE_CTYPES = os.name == "nt"
except ImportError:
    HAVE_CTYPES = False

# ----------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------
SAMPLE_RATE = 44100
BLOCK_SIZE = 512                  # ~11.6 ms per block, good to ~30 WPM
FFT_SIZE = 4096                   # zero-padded FFT for the block above - see
                                   # FREQ_LOCK_HZ for why the padding matters
# Expected CW tone range (Hz).  The floor is 500, not lower, because a
# voice's fundamental (roughly 100-500 Hz) can hold one pure pitch long enough
# to pass every other check; in a recorded noisy room nearly all the
# remaining false characters were below 500 Hz.  Transmit is clamped to match.
FREQ_MIN, FREQ_MAX = 500, 1600
# The frequency meter reads "< 500 Hz" when the loudest point from
# BELOW_BAND_MIN_HZ up to FREQ_MAX is a clear tone below the band: a true peak
# (not the range's edge, where mains hum's skirt lands) standing
# BELOW_BAND_LINE_DB above the median of that whole range.  Otherwise a sender
# keyed at 450 Hz shows only a dim in-band reading, which looks like "lower the
# squelch".  The reading is held BELOW_BAND_HOLD_S so dits show steadily.
BELOW_BAND_MIN_HZ = 200
BELOW_BAND_LINE_DB = 25.0
BELOW_BAND_HOLD_S = 0.5
HISTORY_SECONDS = 120             # performance graph window
BLOCK_SECONDS = BLOCK_SIZE / SAMPLE_RATE

# --- Signal gating (these are what keep silence from decoding as ETETT) -----
DEFAULT_SQUELCH_DB = 14.0   # peak-vs-band SNR needed to open the gate
SQUELCH_HOLD_DB = 6.0       # gate stays open this many dB below squelch
# A bare 512-sample FFT gives ~86 Hz bins, so two unrelated noise bursts land
# in "the same bin" by pure chance far more often than intuition suggests -
# this is what let room/RF noise re-acquire as if it were a held tone even
# after the block-RMS and SNR gates above.  Zero-padding the FFT to FFT_SIZE
# doesn't add latency (still only 512 real samples per block) but sharpens
# the peak estimate to ~10.8 Hz/bin, so the lock tolerance below can require
# real frequency agreement instead of "within a bin's width of noise".
FREQ_LOCK_HZ = 15.0         # acquisition: tone must hold within ~1.4 bins
FREQ_HOLD_HZ = 110.0        # sustain: allow warble/drift on an acquired tone
# These two must stay equal.  The gate opens (n-1) blocks late and closes
# (n-1) blocks late, so matching them cancels the bias out of mark and gap
# durations instead of shaving a block off every mark.
# Raised from 2 to 3: two matching blocks in a row still happens by pure
# chance often enough for noise to fake a held tone (see FREQ_LOCK_HZ above);
# three in a row is a much rarer coincidence.  Costs some top speed - a dit
# needs to clearly outlast 3 blocks (~35 ms) to be recognized reliably, which
# tests out solidly to ~30 WPM on a clean tone and degrades above that.  A
# real radio (warble, static) will be worse than a clean synthetic test, so
# treat this as an upper bound.  Lower back to 2 if you need faster decode
# and can tolerate more false positives.
MIN_ON_BLOCKS = 3           # consecutive stable blocks before "tone on"
MIN_OFF_BLOCKS = 3          # consecutive bad blocks before "tone off"
# Release relative to the mark's own level, not an absolute SNR.  Heard over
# the air (speaker -> room -> mic), every tone rings on for tens of ms after
# it stops.  That tail is still a clean, locked tone sitting far above the
# band floor - measured ~35 dB SNR while its level had already fallen 30 dB -
# so an SNR threshold never sees the gap, and the louder the signal the worse
# it gets.  Intra-character gaps vanished and whole letters merged into one
# mark ("CQ CQ" decoded as "MMN").  The tone's level against its own peak
# does drop at once, so the gate releases when it falls RELEASE_DB below that
# peak.  The peak is then held, decaying REF_DECAY_DB per block, and a new
# mark must come back within RELEASE_DB of it - otherwise the fading tail,
# still a perfectly good-looking tone, would immediately re-open the gate.
# 6 dB measured best against real speaker->mic recordings, a measured
# ring-out model (tools/roundtrip_test.py ROOM pass) and a few dB of level
# flutter: 10 dB still let 25 WPM gaps vanish; 5 dB chopped fluttering marks.
RELEASE_DB = 6.0
REF_DECAY_DB = 1.0          # per block (~86 dB/s): gone in a few hundred ms
# Once the level is FAST_OFF_DB below the peak the tone has unambiguously
# ended, so each such block counts FAST_OFF_STEP toward MIN_OFF_BLOCKS.  The
# release already trails the real key-up by the fade down to RELEASE_DB;
# without this the gate closes ~1.5 blocks later than it opens, which
# swallows a 25 WPM gap whole.  A step of 3 (close at once) is too eager: the
# block straddling a clean key-up already reads as a deep drop.
FAST_OFF_DB = 12.0
FAST_OFF_STEP = 2
# Fraction of in-band energy required in the peak's own mainlobe.  A CW tone
# (or a whistle) is one sinusoid and lands near 0.95+.  A voice is several
# simultaneous harmonics and formants, so even a clear, steady pitch only
# carries a minority share - a synthetic vowel measured ~0.4 in testing.
# This is the check that keeps talking near the mic from decoding as Morse,
# which SNR and frequency-lock alone do not address (a sustained vowel can
# hold one dominant pitch just as steadily as a real tone does).
TONE_PURITY_MIN = 0.65
# Switching on also needs the current block to be this pure.  A hummed or
# rounded vowel puts most of its energy in the fundamental and read 0.89-0.91
# here, enough to decode as a stream of H; a real tone reads 0.99+ once it
# fills the block.  A tone still ramping up just switches on a block later.
ACQUIRE_PURITY_MIN = 0.95
ABS_RMS_FLOOR = 0.0015      # absolute silence floor, ignores digital quiet
# Deliberately low.  Broadband RMS is a poor signal test - a real tone can sit
# at the same total power as room hiss - so this only rejects near-silence and
# leaves discrimination to the SNR and frequency-lock checks, which measure the
# tone itself rather than the whole band.
RMS_OVER_NOISE = 1.15       # block RMS must beat the tracked noise RMS by this
BURST_IDLE_RESET = 6.0      # seconds of quiet that ends a receive burst
POP_AFTER_MARKS = 3         # marks in a burst before forcing window to front
MAX_TEXT_LINES = 2000       # trim the decoded-text pane above this many lines
# A 2-letter phrasebook code is only 2 letters of "coincidence" away from any
# noise-decoded word - 130 of the 676 possible two-letter combinations are a
# real code, about 19%.  A borderline word (SNR just barely over squelch) is
# exactly the kind the gate above still occasionally lets through, so require
# a comfortable margin before trusting a match enough to announce it as a
# phrase.  The raw decoded letters still show either way - this only gates
# the confident "here is what that meant" annotation.
PHRASE_SNR_MARGIN_DB = 6.0

APP_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(APP_DIR, "logs")
CONFIG_PATH = os.path.join(APP_DIR, "morse_config.json")
PHRASEBOOK_PATH = os.path.join(APP_DIR, "phrasebook.json")

DEFAULT_PHRASES = [
    "OK", "ROGER", "THANK YOU", "PLEASE REPEAT", "STANDING BY",
    "OVER", "OVER AND OUT", "WAIT", "73", "QRZ?",
]

MORSE_TABLE = {
    ".-": "A", "-...": "B", "-.-.": "C", "-..": "D", ".": "E", "..-.": "F",
    "--.": "G", "....": "H", "..": "I", ".---": "J", "-.-": "K", ".-..": "L",
    "--": "M", "-.": "N", "---": "O", ".--.": "P", "--.-": "Q", ".-.": "R",
    "...": "S", "-": "T", "..-": "U", "...-": "V", ".--": "W", "-..-": "X",
    "-.--": "Y", "--..": "Z",
    "-----": "0", ".----": "1", "..---": "2", "...--": "3", "....-": "4",
    ".....": "5", "-....": "6", "--...": "7", "---..": "8", "----.": "9",
    ".-.-.-": ".", "--..--": ",", "..--..": "?", "-..-.": "/", "-...-": "=",
    ".-.-.": "+", "-.--.": "(", "-.--.-": ")", ".--.-.": "@", "---...": ":",
    ".----.": "'", "-....-": "-", "..--.-": "_", ".-..-.": '"', "...-..-": "$",
    "-.-.--": "!", ".-...": "&", "-.-.-": "<KA>", "...-.-": "<SK>",
    "........": "<ERR>",
}

TEXT_TO_MORSE = {v: k for k, v in MORSE_TABLE.items() if len(v) == 1}


# ----------------------------------------------------------------------------
# DSP: tone detection per audio block
# ----------------------------------------------------------------------------
class ToneDetector:
    """Gates on a steady CW carrier and rejects room noise and speech.

    Three independent conditions must hold before the gate opens:
      1. Block RMS clears an absolute floor and the tracked noise RMS.
      2. Peak-vs-band SNR clears the squelch setting.
      3. The peak frequency stays inside one FFT bin for several blocks.

    Condition 3 does the heavy lifting.  A real tone pins the same bin block
    after block; noise peaks hop across the band every 11 ms.
    """

    def __init__(self, squelch_db=DEFAULT_SQUELCH_DB):
        self.squelch_db = squelch_db
        self.window = np.hanning(BLOCK_SIZE)
        self.pad_factor = FFT_SIZE // BLOCK_SIZE
        self.freqs = np.fft.rfftfreq(FFT_SIZE, 1.0 / SAMPLE_RATE)
        band = (self.freqs >= FREQ_MIN) & (self.freqs <= FREQ_MAX)
        self.band_idx = np.where(band)[0]
        self.wide_idx = np.where((self.freqs >= BELOW_BAND_MIN_HZ)
                                 & (self.freqs <= FREQ_MAX))[0]
        self.n_low = int(np.sum(self.freqs[self.wide_idx] < FREQ_MIN))
        self.below_band = False       # loudest tone is under FREQ_MIN
        self.noise_rms = ABS_RMS_FLOOR
        self.tone_on = False
        self.lock_freq = 0.0
        self.stable = 0
        self.bad = 0
        self.last_freq = 0.0
        self.last_snr_db = 0.0
        self.last_peak_freq = 0.0     # strongest in-band tone, gate or no gate
        self.ref_db = -200.0          # recent mark peak level, see RELEASE_DB

    def measure(self, block):
        """Read the block without touching any gate state.

        Used for the live meters while transmitting, so our own tone cannot
        pollute the noise tracking that the receive gate depends on.
        """
        spec = np.abs(np.fft.rfft(block * self.window, n=FFT_SIZE))
        band = spec[self.band_idx]
        peak_i = int(np.argmax(band))
        peak_mag = float(band[peak_i])
        peak_freq = float(self.freqs[self.band_idx[peak_i]])

        # Exclusion width is in original (non-padded) bins: the Hanning
        # mainlobe for a BLOCK_SIZE-sample window is a couple of those bins
        # wide regardless of how finely we've zero-padded the FFT, so this
        # must scale with the padding factor or a real tone's own mainlobe
        # leaks into its noise reference and understates its SNR.
        mask = np.ones(len(band), dtype=bool)
        excl = 2 * self.pad_factor
        lo, hi = max(0, peak_i - excl), min(len(band), peak_i + excl + 1)
        mask[lo:hi] = False
        noise = float(np.median(band[mask])) if mask.any() else 1e-9
        noise = max(noise, 1e-9)

        snr_db = 20.0 * float(np.log10(max(peak_mag / noise, 1e-6)))
        rms = float(np.sqrt(np.mean(block ** 2)))

        # Tonality: what fraction of the in-band energy sits in the peak's
        # own mainlobe.  A CW carrier is one sinusoid, so nearly all of it
        # does.  A voice is several simultaneous harmonics plus formants, so
        # even a clearly dominant pitch only accounts for a minority of the
        # total - this is what tells a whistled/keyed tone apart from
        # someone talking near the mic, which the SNR check alone cannot.
        total_energy = float(np.sum(band.astype(np.float64) ** 2)) + 1e-12
        peak_energy = float(np.sum(band[lo:hi].astype(np.float64) ** 2))
        purity = peak_energy / total_energy

        level_db = 20.0 * float(np.log10(max(peak_mag, 1e-9)))

        # Meter diagnostic only; never part of the gate decision.
        wide = spec[self.wide_idx]
        top = int(np.argmax(wide))
        self.below_band = (
            0 < top < self.n_low
            and wide[top] > float(np.median(wide))
            * 10 ** (BELOW_BAND_LINE_DB / 20))
        return peak_freq, snr_db, rms, purity, level_db

    def process(self, block):
        peak_freq, snr_db, rms, purity, level_db = self.measure(block)
        self.last_snr_db = snr_db
        if not self.tone_on:
            self.ref_db = max(self.ref_db - REF_DECAY_DB, -200.0)
        near = level_db >= self.ref_db - RELEASE_DB

        if not self.tone_on:
            self.noise_rms = 0.99 * self.noise_rms + 0.01 * rms

        loud = rms > max(ABS_RMS_FLOOR, self.noise_rms * RMS_OVER_NOISE)
        # Only report a below-band tone above the gate's absolute floor: a
        # quiet room's steady low hum line is real but not a sender.  (Not
        # `loud`: the noise tracker learns a tone that never opens the gate.)
        self.below_band = self.below_band and rms > ABS_RMS_FLOOR
        need_db = (self.squelch_db - SQUELCH_HOLD_DB if self.tone_on
                   else self.squelch_db)
        # Acquiring a tone is strict; holding one already acquired is loose,
        # so FM warble on a walkie-talkie cannot chop a mark in half.
        tol = FREQ_HOLD_HZ if self.tone_on else FREQ_LOCK_HZ
        locked = abs(peak_freq - self.lock_freq) <= tol
        good = (loud and near and snr_db >= need_db
                and purity >= TONE_PURITY_MIN)
        self.last_peak_freq = peak_freq

        if self.tone_on:
            if good and locked:
                self.bad = 0
                self.ref_db = max(self.ref_db, level_db)
                self.lock_freq = 0.9 * self.lock_freq + 0.1 * peak_freq
                self.last_freq = self.lock_freq
            else:
                # Deep drop = tone has clearly ended; see FAST_OFF_DB.
                self.bad += (FAST_OFF_STEP
                             if level_db < self.ref_db - FAST_OFF_DB else 1)
                if self.bad >= MIN_OFF_BLOCKS:
                    self.tone_on = False
                    self.stable = 0
        else:
            if good and locked and self.stable:
                self.stable += 1
                self.lock_freq = 0.7 * self.lock_freq + 0.3 * peak_freq
            elif good:
                self.stable = 1
                self.lock_freq = peak_freq
            else:
                self.stable = 0
            if self.stable >= MIN_ON_BLOCKS and purity >= ACQUIRE_PURITY_MIN:
                self.tone_on = True
                self.bad = 0
                self.ref_db = max(self.ref_db, level_db)
                self.last_freq = self.lock_freq

        return self.tone_on, self.last_freq if self.tone_on else 0.0, snr_db


# ----------------------------------------------------------------------------
# Morse timing decoder
# ----------------------------------------------------------------------------
class MorseDecoder:
    """Turns on/off durations into dits, dahs, letters, and words.

    Adapts dit length from observed mark durations so it follows the
    sender's speed. WPM = 1200 / dit_ms (PARIS standard).
    """

    def __init__(self, on_symbol, on_char, on_gap_word):
        self.dit_ms = 80.0            # initial guess (~15 WPM)
        self.current_symbol = ""
        self.on_symbol = on_symbol    # callback(symbol_char)  '.' or '-'
        self.on_char = on_char        # callback(morse, text, valid)
        self.on_gap_word = on_gap_word
        self.mark_start = None
        self.gap_start = None
        self.state = False
        # Rolling window, not a lifetime count: most noise-decoded symbols
        # still map to *some* letter (E/T/I/S/H/N are the shortest patterns
        # and the easiest for a stray blip to fake), so a cumulative ratio
        # only ever climbs and stays high - it can't reflect a bad patch of
        # decoding once enough good history has piled up ahead of it.
        self.recent_valid = deque(maxlen=40)
        self.pending_single = None     # held-back first char, see _flush_char
        self.chars_in_burst = 0
        self.marks = deque(maxlen=24)  # recent mark durations, ms
        self.primed = False            # have we learned the sender's speed?
        self.prime_buf = []            # events held back while learning
        self.prime_gaps = []           # gap durations seen while learning

    @property
    def wpm(self):
        return 1200.0 / self.dit_ms if self.dit_ms > 0 else 0.0

    @property
    def confidence(self):
        if not self.recent_valid:
            return 100.0
        return 100.0 * sum(self.recent_valid) / len(self.recent_valid)

    def reset_partial(self):
        """End a burst: drop in-flight state and re-learn speed next time.

        Re-priming per burst means a new sender at a different speed is
        picked up from their first character instead of being decoded
        against the previous sender's timing.
        """
        self.current_symbol = ""
        self.gap_start = None
        self.state = False
        self.pending_single = None
        self.chars_in_burst = 0
        self.primed = False
        self.prime_buf = []
        self.prime_gaps = []
        self.marks.clear()

    def _adapt(self, mark_ms):
        """Re-estimate dit length from the recent mark-duration distribution.

        Nudging a single running average converges far too slowly: a 25 WPM
        sender needs 48 ms dits, and starting from 80 ms the first several
        characters decode against a stale threshold.  Instead, split the
        recent marks into a short cluster and a long cluster and read the dit
        length off both, which locks on within about one character.
        """
        self.marks.append(mark_ms)
        arr = np.asarray(self.marks, dtype=float)
        if len(arr) < 4:
            return          # priming already seeded a usable estimate

        lo, hi = float(arr.min()), float(arr.max())
        # True dit:dah is 1:3, so require clear separation before splitting.
        # Block quantisation alone spreads identical dits by up to ~1.3x.
        if hi / max(lo, 1e-6) <= 2.2:
            # A uniform run carries no dit/dah information at all - "MO" is
            # five dahs and no dits - so leave the estimate alone.  Reading
            # such a run as dits triples dit_ms and the next real dah then
            # decodes as a dit.
            return

        thr = float(np.sqrt(lo * hi))
        dits, dahs = arr[arr < thr], arr[arr >= thr]
        if not (len(dits) and len(dahs)):
            return
        est = 0.5 * (float(dits.mean()) + float(dahs.mean()) / 3.0)
        # Converge quickly while the burst is young, then settle.
        w = 0.5 if len(arr) < 8 else 0.2
        self.dit_ms = float(np.clip((1.0 - w) * self.dit_ms + w * est,
                                    15.0, 400.0))

    def _flush_char(self):
        if not self.current_symbol:
            return
        morse = self.current_symbol
        self.current_symbol = ""
        text = MORSE_TABLE.get(morse)
        self.recent_valid.append(0 if text is None else 1)
        if text is None:
            self.on_char(morse, "", False)
            return

        # Hold back the very first character of a burst until a second one
        # confirms it.  Noise arrives as isolated blips; real traffic arrives
        # in runs.  Scoping this to the burst rather than each word means a
        # legitimate one-letter word ("I", "A") mid-message still shows.
        if self.chars_in_burst == 0 and self.pending_single is None:
            self.pending_single = (morse, text)
            return

        if self.pending_single is not None:
            held_morse, held_text = self.pending_single
            self.pending_single = None
            self.chars_in_burst += 1
            self.on_char(held_morse, held_text, True)
        self.chars_in_burst += 1
        self.on_char(morse, text, True)

    def _word_gap(self):
        if self.pending_single is not None:
            # Never confirmed by a following character: it was noise.  It was
            # optimistically recorded as valid in _flush_char; correct that
            # now that it's been unmasked, so confidence reflects reality.
            held_morse = self.pending_single[0]
            self.pending_single = None
            if self.recent_valid:
                self.recent_valid.pop()
                self.recent_valid.append(0)
            self.on_char(held_morse, "", False)
        self.on_gap_word()

    def _seed_from_marks(self):
        """Set dit length outright from what was collected while priming.

        Marks are used first when they show both a short and a long cluster.
        When every mark happens to be the same length - "OT" is four dahs in
        a row - marks carry no scale information at all, and assuming they
        are dits inflates every threshold threefold and merges the whole
        burst into one symbol.  Gaps settle it: the inter-element gap is
        exactly one dit and is the shortest gap in any transmission.
        """
        # Every duration in Morse is 1, 3, or 7 dit units, so marks and gaps
        # pooled together form clusters at those multiples rather than a
        # smooth spread.  The dit is the mean of the smallest cluster.
        #
        # Pooling marks with gaps is what makes this work when every mark
        # happens to be a dah ("OT" is four in a row): the inter-element gaps
        # are still exactly one dit.  Requiring two members rejects a lone
        # detector glitch, which as a bare minimum would drag the estimate far
        # too low and shatter the burst into single elements.
        samples = sorted(list(self.marks) + list(self.prime_gaps))
        if not samples:
            return
        groups, cur = [], [samples[0]]
        for v in samples[1:]:
            if v <= cur[0] * 1.7:
                cur.append(v)
            else:
                groups.append(cur)
                cur = [v]
        groups.append(cur)
        base = next((g for g in groups if len(g) >= 2), groups[0])
        self.dit_ms = float(np.clip(sum(base) / len(base), 15.0, 400.0))

    def _prime(self):
        """Lock in the speed estimate, then replay what we held back."""
        self._seed_from_marks()
        self.primed = True
        buf, self.prime_buf = self.prime_buf, []
        self.prime_gaps = []
        # Replay without adapting: these marks are the evidence the estimate
        # was just derived from, so re-feeding them would double-count them
        # and drag dit_ms back toward the cold-start guess.
        for kind, dur in buf:
            self._dispatch(kind, dur, adapt=False)

    def _dispatch(self, kind, dur, adapt=True):
        if kind == "m":
            if adapt:
                self._adapt(dur)
            sym = "." if dur < self.dit_ms * 2.0 else "-"
            self.current_symbol += sym
            self.on_symbol(sym)
        else:
            if dur >= self.dit_ms * 2.0:
                self._flush_char()
            if dur >= self.dit_ms * 5.0:
                self._word_gap()

    def _feed(self, kind, dur):
        """Route a mark or gap, holding the first few back to learn speed.

        Deciding a character boundary needs a dit estimate, and a cold start
        has none.  Buffering the opening marks costs a fraction of a second
        and makes the first character decode correctly instead of being
        merged into the second.
        """
        if self.primed:
            self._dispatch(kind, dur)
            return
        self.prime_buf.append((kind, dur))
        if kind == "g":
            self.prime_gaps.append(dur)
        else:
            self.marks.append(dur)
            if len(self.marks) >= 4:
                self._prime()

    def update(self, tone_on, now):
        if tone_on and not self.state:
            # gap ended
            if self.gap_start is not None:
                self._feed("g", (now - self.gap_start) * 1000.0)
            self.mark_start = now
            self.state = True
        elif not tone_on and self.state:
            # mark ended
            mark_ms = (now - self.mark_start) * 1000.0
            if mark_ms >= self.dit_ms * 0.3:   # ignore sub-glitch blips
                self._feed("m", mark_ms)
            self.gap_start = now
            self.state = False
        elif not tone_on and self.gap_start is not None:
            # long idle: flush pending character and word break
            gap_ms = (now - self.gap_start) * 1000.0
            if gap_ms >= self.dit_ms * 7.0:
                if not self.primed and self.prime_buf:
                    # Burst ended before priming filled up; go with what we
                    # have rather than swallowing a short transmission.
                    self._prime()
                if self.current_symbol:
                    self._flush_char()
                self._word_gap()
                self.gap_start = now  # avoid repeated word gaps
            elif gap_ms >= self.dit_ms * 2.0 and self.current_symbol:
                self._flush_char()


# ----------------------------------------------------------------------------
# Phrase codebook
# ----------------------------------------------------------------------------
class PhraseBook:
    """Short codes standing in for full canned phrases.

    Morse charges by the element, so a long sentence is expensive to send:
    the average phrase here costs about 172 elements against 26 for its code,
    which at 20 WPM is 10.3 seconds versus 1.5.  Sending the code and
    expanding it on arrival buys back most of that airtime.
    """

    def __init__(self, path=PHRASEBOOK_PATH):
        self.categories = []
        self.by_code = {}
        self.by_phrase = {}
        self.longest = 1              # words in the longest phrase
        self.load(path)

    def load(self, path):
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        for cat in data.get("categories", []):
            entries = []
            for e in cat.get("entries", []):
                code, phrase = e.get("code", ""), e.get("phrase", "")
                if not code or not phrase:
                    continue
                item = {"code": code, "phrase": phrase,
                        "meaning": e.get("meaning", ""),
                        "category": cat.get("name", "")}
                entries.append(item)
                self.by_code[code] = item
                self.by_phrase[phrase] = item
                self.longest = max(self.longest, len(phrase.split()))
            if entries:
                self.categories.append({"name": cat.get("name", ""),
                                        "entries": entries})

    @property
    def count(self):
        return len(self.by_code)

    def match(self, words):
        """Find a code or a full phrase at the tail of recent decoded words.

        Returns (entry, words_consumed) or None.  Codes are checked first
        since they are the common case; full phrases are matched longest
        first so a phrase never loses to one of its own prefixes.
        """
        if not words:
            return None
        hit = self.by_code.get(words[-1])
        if hit:
            return hit, 1
        for n in range(min(len(words), self.longest), 1, -1):
            hit = self.by_phrase.get(" ".join(words[-n:]))
            if hit:
                return hit, n
        return None


# ----------------------------------------------------------------------------
# Application
# ----------------------------------------------------------------------------
class MorseDashboard(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Morse Decoding Dashboard")
        self.geometry("1180x950")
        self.configure(bg="#101418")

        cfg = self._load_config()
        self.keywords = cfg.get("keywords", ["SOS", "MAYDAY", "CQ"])
        self.morse_alerts = cfg.get("morse_alerts", ["...---..."])
        self.phrases = cfg.get("phrases", list(DEFAULT_PHRASES))
        self.squelch_db = float(cfg.get("squelch_db", DEFAULT_SQUELCH_DB))
        self.tx_wpm_default = float(cfg.get("tx_wpm", 20.0))

        self.tx_active = False
        self.dictating = False
        self.dict_buffer = []
        self.dict_speech_seen = False
        self.dict_silence_start = None
        self.audio_q = queue.Queue(maxsize=200)
        self.detector = ToneDetector(self.squelch_db)
        self.decoder = MorseDecoder(self._on_symbol, self._on_char,
                                    self._on_word_gap)
        self.running = False
        self.stream = None

        # State shared with GUI thread
        self.lock = threading.Lock()
        self.live_freq = 0.0
        self.live_snr = 0.0
        self.tone_state = False
        self.pending_text = []        # (kind, payload) events from worker
        self.snr_history = deque(maxlen=int(HISTORY_SECONDS * 4))
        self.conf_history = deque(maxlen=int(HISTORY_SECONDS * 4))
        self.wpm_history = deque(maxlen=int(HISTORY_SECONDS * 4))

        self.recent_morse = ""        # rolling raw symbol buffer
        self.word_buffer = ""         # current word being built
        self.word_snr = []            # per-block SNR while tone is on, this word
        self.last_tx = ""             # last transmitted message
        self.burst_active = False     # a receive burst is in progress
        self.last_signal_t = 0.0
        self.burst_marks = 0          # gated marks so far this burst
        self.popped = False           # already forced to front this burst
        self.peak_freq = 0.0          # strongest in-band tone, gate or no gate
        self.below_band_t = -1e9      # last time the loudest tone was < FREQ_MIN
        self.book = PhraseBook()
        self.rx_words = deque(maxlen=16)   # recent decoded words, for lookup
        self.book_win = None

        # Transmit follow-along state
        self.tx_marks = []            # (char, morse, start_seconds)
        self.tx_i = 0
        self.tx_t0 = 0.0

        # Logging
        os.makedirs(LOG_DIR, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.log_path = os.path.join(LOG_DIR, f"morse_log_{stamp}.csv")
        with open(self.log_path, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(
                ["timestamp", "event", "text", "morse", "freq_hz",
                 "wpm", "snr_db", "confidence_pct"])

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(60, self._gui_tick)

    # ------------------------------------------------------------- config ----
    def _load_config(self):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_config(self):
        data = {
            "keywords": self.keywords,
            "morse_alerts": self.morse_alerts,
            "phrases": self.phrases,
            "squelch_db": self.squelch_db,
            "tx_wpm": self.tx_wpm_default,
        }
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except OSError:
            pass

    # ---------------------------------------------------------------- UI ----
    def _build_ui(self):
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TButton", padding=6)

        top = tk.Frame(self, bg="#101418")
        top.pack(fill="x", padx=10, pady=8)

        self.btn_start = ttk.Button(top, text="Start Listening",
                                    command=self.start)
        self.btn_start.pack(side="left")
        self.btn_stop = ttk.Button(top, text="Stop", command=self.stop,
                                   state="disabled")
        self.btn_stop.pack(side="left", padx=6)
        ttk.Button(top, text="Clear Text", command=self._clear_text)\
            .pack(side="left", padx=6)
        ttk.Button(top, text="Phrase Book",
                   command=self._open_phrasebook).pack(side="left")

        tk.Label(top, text="Squelch", fg="#8b98a5", bg="#101418",
                 font=("Segoe UI", 9)).pack(side="left", padx=(14, 2))
        self.squelch_spin = tk.Spinbox(top, from_=6, to=40, width=4,
                                       increment=1, bg="#0a0d10", fg="#c9d4de",
                                       command=self._apply_squelch)
        self.squelch_spin.delete(0, "end")
        self.squelch_spin.insert(0, str(int(self.squelch_db)))
        self.squelch_spin.bind("<Return>", lambda e: self._apply_squelch())
        self.squelch_spin.bind("<FocusOut>", lambda e: self._apply_squelch())
        self.squelch_spin.pack(side="left")
        tk.Label(top, text="dB  (raise if noise decodes as text)",
                 fg="#5c6a76", bg="#101418",
                 font=("Segoe UI", 8)).pack(side="left", padx=(4, 0))

        self.status_lbl = tk.Label(top, text="Idle", fg="#8b98a5",
                                   bg="#101418", font=("Consolas", 11))
        self.status_lbl.pack(side="right")

        self.topmost_var = tk.BooleanVar(value=False)
        tk.Checkbutton(top, text="Always on Top",
                       variable=self.topmost_var,
                       command=self._toggle_topmost,
                       fg="#c9d4de", bg="#101418",
                       activebackground="#101418",
                       activeforeground="#7CFC9A",
                       selectcolor="#0a0d10",
                       font=("Segoe UI", 9)).pack(side="right", padx=12)

        tk.Label(top, text="Opacity", fg="#8b98a5", bg="#101418",
                 font=("Segoe UI", 9)).pack(side="right", padx=(0, 2))
        self.opacity = tk.Scale(top, from_=40, to=100, orient="horizontal",
                                length=90, showvalue=False,
                                command=self._set_opacity,
                                bg="#101418", fg="#c9d4de",
                                troughcolor="#0a0d10",
                                highlightthickness=0)
        self.opacity.set(100)
        self.opacity.pack(side="right")

        # Live meters row
        meters = tk.Frame(self, bg="#101418")
        meters.pack(fill="x", padx=10)
        self.freq_lbl = self._meter(meters, "Frequency", "--- Hz")
        self.wpm_lbl = self._meter(meters, "Speed", "-- WPM")
        self.snr_lbl = self._meter(meters, "SNR", "-- dB")
        self.conf_lbl = self._meter(meters, "Decode Confidence", "--- %")
        self.tone_lbl = self._meter(meters, "Carrier", "OFF")

        # Decoded text area
        txt_frame = tk.LabelFrame(self, text=" Decoded Text ",
                                  fg="#c9d4de", bg="#101418",
                                  font=("Segoe UI", 10, "bold"))
        txt_frame.pack(fill="both", expand=True, padx=10, pady=6)
        self.text = tk.Text(txt_frame, height=8, bg="#0a0d10", fg="#7CFC9A",
                            insertbackground="#7CFC9A",
                            font=("Consolas", 16), wrap="word")
        self.text.pack(fill="both", expand=True, padx=6, pady=6)
        self.text.tag_configure("alert", foreground="#ff5c5c",
                                font=("Consolas", 16, "bold"))
        self.text.tag_configure("tx", foreground="#f0a35e")
        self.text.tag_configure("txcur", foreground="#101418",
                                background="#f0a35e",
                                font=("Consolas", 16, "bold"))
        self.text.tag_configure("expand", foreground="#5eb1f0",
                                font=("Consolas", 15, "bold"))
        self.text.tag_configure("meaning", foreground="#8b98a5",
                                font=("Consolas", 12, "italic"))

        # Symbol strip (raw dits/dahs)
        self.symbol_lbl = tk.Label(self, text="", fg="#f0c674", bg="#101418",
                                   font=("Consolas", 13), anchor="w")
        self.symbol_lbl.pack(fill="x", padx=14)

        # Last decoded phrase-book expansion
        self.expand_lbl = tk.Label(self, text="", fg="#5eb1f0", bg="#101418",
                                   font=("Consolas", 12, "bold"), anchor="w")
        self.expand_lbl.pack(fill="x", padx=14)

        # Transmit panel
        tx_frame = tk.LabelFrame(self, text=" Transmit (plays Morse tone "
                                 "through speakers) ",
                                 fg="#c9d4de", bg="#101418",
                                 font=("Segoe UI", 10, "bold"))
        tx_frame.pack(fill="x", padx=10, pady=6)

        # Row 1: multi-line message box + dictation button
        row1 = tk.Frame(tx_frame, bg="#101418")
        row1.pack(fill="x", padx=8, pady=(8, 4))
        self.tx_entry = tk.Text(row1, height=4, bg="#0a0d10", fg="#7CFC9A",
                                insertbackground="#7CFC9A",
                                font=("Consolas", 13), wrap="word")
        self.tx_entry.pack(side="left", fill="both", expand=True)
        self.tx_entry.bind("<Return>", self._entry_return)
        self.tx_entry.bind("<Shift-Return>", lambda e: None)

        mic_col = tk.Frame(row1, bg="#101418")
        mic_col.pack(side="left", fill="y", padx=(8, 0))
        self.btn_mic = tk.Button(mic_col, text="\U0001F3A4\nDictate",
                                 command=self.toggle_dictation,
                                 bg="#1c242c", fg="#c9d4de",
                                 activebackground="#2a3540",
                                 relief="flat", width=8, height=3,
                                 font=("Segoe UI", 9, "bold"))
        self.btn_mic.pack(fill="both", expand=True)

        # Row 2: controls + live "now sending" readout
        row2 = tk.Frame(tx_frame, bg="#101418")
        row2.pack(fill="x", padx=8, pady=(0, 8))
        tk.Label(row2, text="WPM", fg="#8b98a5", bg="#101418")\
            .pack(side="left", padx=(0, 2))
        self.tx_wpm = tk.Spinbox(row2, from_=5, to=45, width=4,
                                 bg="#0a0d10", fg="#c9d4de")
        self.tx_wpm.delete(0, "end")
        self.tx_wpm.insert(0, str(int(self.tx_wpm_default)))
        self.tx_wpm.pack(side="left")
        ttk.Button(row2, text="Match RX", width=9,
                   command=self._match_rx_speed).pack(side="left", padx=4)
        tk.Label(row2, text="Hz", fg="#8b98a5", bg="#101418")\
            .pack(side="left", padx=(10, 2))
        self.tx_freq = tk.Spinbox(row2, from_=FREQ_MIN, to=1000,
                                  increment=50, width=5,
                                  bg="#0a0d10", fg="#c9d4de")
        self.tx_freq.delete(0, "end"); self.tx_freq.insert(0, "700")
        self.tx_freq.pack(side="left")
        self.btn_tx = ttk.Button(row2, text="Transmit",
                                 command=self.transmit)
        self.btn_tx.pack(side="left", padx=10)
        self.btn_resend = ttk.Button(row2, text="Resend Last",
                                     command=self.resend,
                                     state="disabled")
        self.btn_resend.pack(side="left")
        ttk.Button(row2, text="Stop TX", command=self.stop_tx)\
            .pack(side="left", padx=10)
        self.dict_lbl = tk.Label(row2, text="", fg="#f0a35e", bg="#101418",
                                 font=("Segoe UI", 9, "bold"))
        self.dict_lbl.pack(side="left", padx=8)
        self.tx_now_lbl = tk.Label(row2, text="", fg="#f0a35e", bg="#101418",
                                   font=("Consolas", 15, "bold"))
        self.tx_now_lbl.pack(side="right", padx=8)
        tk.Label(row2, text="Sending", fg="#5c6a76", bg="#101418",
                 font=("Segoe UI", 8)).pack(side="right")

        # Bottom row: alerts + quick phrases + performance graph
        bottom = tk.Frame(self, bg="#101418")
        bottom.pack(fill="both", expand=True, padx=10, pady=6)

        alert_frame = tk.LabelFrame(bottom, text=" Alert Keywords ",
                                    fg="#c9d4de", bg="#101418",
                                    font=("Segoe UI", 10, "bold"))
        alert_frame.pack(side="left", fill="y", padx=(0, 8))
        self.kw_list = tk.Listbox(alert_frame, height=8, width=20,
                                  bg="#0a0d10", fg="#c9d4de",
                                  font=("Consolas", 11))
        self.kw_list.pack(padx=6, pady=4)
        for kw in self.keywords + self.morse_alerts:
            self.kw_list.insert("end", kw)
        entry_row = tk.Frame(alert_frame, bg="#101418")
        entry_row.pack(fill="x", padx=6, pady=(0, 6))
        self.kw_entry = tk.Entry(entry_row, width=12, bg="#0a0d10",
                                 fg="#c9d4de", insertbackground="#c9d4de")
        self.kw_entry.pack(side="left")
        ttk.Button(entry_row, text="+", width=3,
                   command=self._add_keyword).pack(side="left", padx=3)
        ttk.Button(entry_row, text="-", width=3,
                   command=self._del_keyword).pack(side="left")
        tk.Label(alert_frame, text="Text (SOS) or raw\nMorse (...---...)",
                 fg="#5c6a76", bg="#101418",
                 font=("Segoe UI", 8)).pack(pady=(0, 4))

        phrase_frame = tk.LabelFrame(bottom, text=" Quick Phrases ",
                                     fg="#c9d4de", bg="#101418",
                                     font=("Segoe UI", 10, "bold"))
        phrase_frame.pack(side="left", fill="y", padx=(0, 8))
        self.ph_list = tk.Listbox(phrase_frame, height=8, width=20,
                                  bg="#0a0d10", fg="#7CFC9A",
                                  font=("Consolas", 11))
        self.ph_list.pack(padx=6, pady=4)
        for ph in self.phrases:
            self.ph_list.insert("end", ph)
        self.ph_list.bind("<Double-Button-1>", lambda e: self._send_phrase())
        ph_row = tk.Frame(phrase_frame, bg="#101418")
        ph_row.pack(fill="x", padx=6, pady=(0, 4))
        self.ph_entry = tk.Entry(ph_row, width=12, bg="#0a0d10",
                                 fg="#c9d4de", insertbackground="#c9d4de")
        self.ph_entry.pack(side="left")
        ttk.Button(ph_row, text="+", width=3,
                   command=self._add_phrase).pack(side="left", padx=3)
        ttk.Button(ph_row, text="-", width=3,
                   command=self._del_phrase).pack(side="left")
        ttk.Button(phrase_frame, text="Send Selected",
                   command=self._send_phrase).pack(fill="x", padx=6)
        tk.Label(phrase_frame, text="Double-click to send.\n"
                 "+ saves the message box.",
                 fg="#5c6a76", bg="#101418",
                 font=("Segoe UI", 8)).pack(pady=(2, 4))

        perf_frame = tk.LabelFrame(bottom, text=" Performance Monitor "
                                   "(green = SNR dB, orange = confidence %, "
                                   "blue = WPM) ",
                                   fg="#c9d4de", bg="#101418",
                                   font=("Segoe UI", 10, "bold"))
        perf_frame.pack(side="left", fill="both", expand=True)
        self.canvas = tk.Canvas(perf_frame, bg="#0a0d10",
                                highlightthickness=0, height=180)
        self.canvas.pack(fill="both", expand=True, padx=6, pady=6)

        self.log_lbl = tk.Label(self, text=f"Log: {self.log_path}",
                                fg="#5c6a76", bg="#101418",
                                font=("Consolas", 9), anchor="w")
        self.log_lbl.pack(fill="x", padx=12, pady=(0, 6))

    def _meter(self, parent, title, initial):
        f = tk.Frame(parent, bg="#181f26", padx=14, pady=6)
        f.pack(side="left", padx=4, pady=4, fill="x", expand=True)
        tk.Label(f, text=title, fg="#8b98a5", bg="#181f26",
                 font=("Segoe UI", 9)).pack()
        lbl = tk.Label(f, text=initial, fg="#e8eef4", bg="#181f26",
                       font=("Consolas", 15, "bold"))
        lbl.pack()
        return lbl

    # ---------------------------------------------------------- phrasebook --
    def _open_phrasebook(self):
        if self.book_win is not None and self.book_win.winfo_exists():
            self.book_win.deiconify()
            self.book_win.lift()
            return
        if not self.book.count:
            messagebox.showinfo(
                "Phrase Book",
                f"No phrases loaded.\n\nExpected:\n{PHRASEBOOK_PATH}")
            return

        win = tk.Toplevel(self)
        self.book_win = win
        win.title(f"Phrase Book — {self.book.count} phrases")
        win.geometry("820x620")
        win.configure(bg="#101418")

        style = ttk.Style(win)
        style.configure("Book.Treeview", background="#0a0d10",
                        fieldbackground="#0a0d10", foreground="#c9d4de",
                        rowheight=22)
        style.configure("Book.Treeview.Heading", background="#181f26",
                        foreground="#c9d4de")

        head = tk.Frame(win, bg="#101418")
        head.pack(fill="x", padx=10, pady=(10, 4))
        tk.Label(head, text="Search", fg="#8b98a5", bg="#101418",
                 font=("Segoe UI", 9)).pack(side="left", padx=(0, 4))
        self.book_search = tk.Entry(head, bg="#0a0d10", fg="#c9d4de",
                                    insertbackground="#c9d4de", width=32)
        self.book_search.pack(side="left")
        self.book_search.bind("<KeyRelease>", lambda e: self._book_fill())
        tk.Label(head, text="code, phrase, or meaning", fg="#5c6a76",
                 bg="#101418", font=("Segoe UI", 8)).pack(side="left", padx=6)

        cols = ("code", "phrase", "meaning")
        tree = ttk.Treeview(win, columns=cols, show="tree headings",
                            style="Book.Treeview", selectmode="browse")
        self.book_tree = tree
        tree.heading("#0", text="Category")
        tree.column("#0", width=170, stretch=False)
        tree.heading("code", text="Code")
        tree.column("code", width=60, stretch=False, anchor="center")
        tree.heading("phrase", text="Phrase")
        tree.column("phrase", width=290)
        tree.heading("meaning", text="Meaning")
        tree.column("meaning", width=280)
        tree.pack(fill="both", expand=True, padx=10, pady=4)
        tree.bind("<Double-Button-1>", lambda e: self._book_send("code"))

        cost = tk.Label(win, text="", fg="#5c6a76", bg="#101418",
                        font=("Consolas", 9), anchor="w")
        cost.pack(fill="x", padx=12)
        self.book_cost = cost
        tree.bind("<<TreeviewSelect>>", lambda e: self._book_cost_update())

        btns = tk.Frame(win, bg="#101418")
        btns.pack(fill="x", padx=10, pady=8)
        ttk.Button(btns, text="Send Code (short)",
                   command=lambda: self._book_send("code")).pack(side="left")
        ttk.Button(btns, text="Send Full Phrase",
                   command=lambda: self._book_send("phrase"))\
            .pack(side="left", padx=6)
        ttk.Button(btns, text="To Message Box",
                   command=lambda: self._book_send("entry")).pack(side="left")
        ttk.Button(btns, text="Add to Quick Phrases",
                   command=self._book_to_quick).pack(side="left", padx=6)
        tk.Label(btns, text="Double-click sends the code",
                 fg="#5c6a76", bg="#101418",
                 font=("Segoe UI", 8)).pack(side="right")

        self._book_fill()

    def _book_fill(self):
        tree = self.book_tree
        tree.delete(*tree.get_children())
        q = self.book_search.get().strip().upper()
        for cat in self.book.categories:
            hits = [e for e in cat["entries"]
                    if not q or q in e["code"] or q in e["phrase"]
                    or q in e["meaning"].upper()]
            if not hits:
                continue
            node = tree.insert("", "end", text=cat["name"], open=bool(q))
            for e in hits:
                tree.insert(node, "end", iid=e["code"],
                            values=(e["code"], e["phrase"], e["meaning"]))

    def _book_selected(self):
        sel = self.book_tree.selection()
        if not sel:
            return None
        return self.book.by_code.get(sel[0])

    def _book_cost_update(self):
        entry = self._book_selected()
        if not entry:
            self.book_cost.config(text="")
            return
        try:
            wpm = float(self.tx_wpm.get())
        except ValueError:
            wpm = 20.0

        def airtime(text):
            dit = 1.2 / wpm
            total = 0.0
            for word in text.split():
                for ch in word:
                    code = TEXT_TO_MORSE.get(ch)
                    if not code:
                        continue
                    for s in code:
                        total += (1 if s == "." else 3) * dit + dit
                    total += 2 * dit
                total += 4 * dit
            return total

        c, p = airtime(entry["code"]), airtime(entry["phrase"])
        self.book_cost.config(
            text=f"At {wpm:.0f} WPM   code {entry['code']}: {c:.1f}s "
                 f"vs full phrase: {p:.1f}s   "
                 f"({100 - 100 * c / p:.0f}% less airtime)")

    def _book_send(self, mode):
        entry = self._book_selected()
        if not entry:
            return
        if mode == "entry":
            self.tx_entry.delete("1.0", "end")
            self.tx_entry.insert("1.0", entry["code"])
            self.tx_entry.focus_set()
            return
        self.transmit(entry["code"] if mode == "code" else entry["phrase"])

    def _book_to_quick(self):
        entry = self._book_selected()
        if not entry or entry["code"] in self.phrases:
            return
        self.phrases.append(entry["code"])
        self.ph_list.insert("end", entry["code"])
        self._save_config()

    def _match_rx_speed(self):
        """Set transmit speed to whatever the last sender was using."""
        wpm = self.decoder.wpm
        if not (4.0 <= wpm <= 45.0):
            return
        self.tx_wpm.delete(0, "end")
        self.tx_wpm.insert(0, str(int(round(wpm))))
        self.tx_wpm_default = float(round(wpm))
        self._save_config()

    def _apply_squelch(self):
        try:
            val = float(self.squelch_spin.get())
        except ValueError:
            return
        self.squelch_db = float(np.clip(val, 6.0, 40.0))
        self.detector.squelch_db = self.squelch_db
        self._save_config()

    # ------------------------------------------------------------- audio ----
    def start(self):
        if sd is None:
            messagebox.showerror(
                "Missing dependency",
                "sounddevice is not installed.\n\nRun:\n"
                "pip install sounddevice numpy")
            return
        if self.running:
            return
        # Start every session from a closed gate and an empty character: a
        # detector left "on" by a mid-tone Stop would otherwise judge new
        # audio by the looser holding check instead of the switch-on one.
        # Let a just-stopped worker finish first (it exits within its 0.25 s
        # queue timeout) so two never decode the same audio.
        old = getattr(self, "worker", None)
        if old is not None and old.is_alive():
            old.join(timeout=1.0)
        self.detector = ToneDetector(self.squelch_db)
        # Finish a word decoded before Stop, or it would run into the next one
        # ("CQ" + "SOS" -> "CQSOS"); then drop any half-built character.
        self._on_word_gap()
        self.decoder.reset_partial()
        while not self.audio_q.empty():
            try:
                self.audio_q.get_nowait()
            except queue.Empty:
                break
        self.running = True
        try:
            self.stream = sd.InputStream(
                samplerate=SAMPLE_RATE, channels=1, blocksize=BLOCK_SIZE,
                dtype="float32", callback=self._audio_cb)
            self.stream.start()
        except Exception as e:
            self.running = False
            messagebox.showerror("Audio error",
                                 f"Could not open microphone:\n{e}")
            return
        self.worker = threading.Thread(target=self._process_loop, daemon=True)
        self.worker.start()
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.status_lbl.config(text="LISTENING", fg="#7CFC9A")
        self._log_event("session_start", "", "")

    def stop(self):
        self.running = False
        if self.stream:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None
        self.btn_start.config(state="normal")
        self.btn_stop.config(state="disabled")
        self.status_lbl.config(text="Stopped", fg="#8b98a5")
        self._log_event("session_stop", "", "")

    def _audio_cb(self, indata, frames, t, status):
        try:
            self.audio_q.put_nowait(indata[:, 0].copy())
        except queue.Full:
            pass

    def _push_meters(self, freq, snr, tone, peak=None):
        with self.lock:
            self.tone_state = tone
            if freq:
                self.live_freq = freq
            if peak:
                # Strongest in-band tone whether or not the gate opened, so a
                # signal that is present but not passing shows up as a
                # diagnostic instead of just reading "--- Hz".
                self.peak_freq = peak
            self.live_snr = snr
            self.snr_history.append(max(0.0, snr))
            self.conf_history.append(self.decoder.confidence)
            self.wpm_history.append(self.decoder.wpm)

    def _process_loop(self):
        while self.running:
            try:
                block = self.audio_q.get(timeout=0.25)
            except queue.Empty:
                # keep decoder timing alive during silence
                self.decoder.update(False, time.monotonic())
                continue
            now = time.monotonic()

            if self.dictating:
                # capture speech instead of decoding Morse
                with self.lock:
                    self.dict_buffer.append(block)
                rms = float(np.sqrt(np.mean(block ** 2)))
                if rms > 0.02:
                    self.dict_speech_seen = True
                    self.dict_silence_start = None
                elif self.dict_speech_seen:
                    if self.dict_silence_start is None:
                        self.dict_silence_start = now
                    elif now - self.dict_silence_start > 1.8:
                        self.after(0, self.stop_dictation)
                self.decoder.update(False, now)
                freq, snr, _, _, _ = self.detector.measure(block)
                self._push_meters(freq, snr, False)
                continue

            if self.tx_active:
                # Our own tone is in the room.  Keep the meters and the graph
                # alive with a read-only measurement, but never let it reach
                # the decoder or the noise tracker.
                self.decoder.update(False, now)
                freq, snr, _, _, _ = self.detector.measure(block)
                self._push_meters(freq, snr, True)
                continue

            tone, freq, snr = self.detector.process(block)
            if tone:
                self.last_signal_t = now
                self.word_snr.append(snr)
            elif (self.burst_active
                  and now - self.last_signal_t > BURST_IDLE_RESET):
                # Burst is over.  Drop half-built characters and the raw
                # buffer so stale symbols cannot fabricate an alert later.
                self.burst_active = False
                self.burst_marks = 0
                self.popped = False
                self.decoder.reset_partial()
                self.word_snr = []
                with self.lock:
                    self.recent_morse = ""
            self.decoder.update(tone, now)
            self._push_meters(freq, snr, tone, self.detector.last_peak_freq)
            if self.detector.below_band:
                self.below_band_t = now

    # ----------------------------------------------------- decoder events ---
    def _on_symbol(self, sym):
        # Surface the window off raw carrier activity rather than waiting for
        # a decoded character.  A few gated marks in a row already mean a real
        # signal, and the user wants to be looking at it before the text
        # resolves - especially if decoding turns out to be imperfect.
        self.burst_marks += 1
        pop = self.burst_marks >= POP_AFTER_MARKS and not self.popped
        if pop:
            self.popped = True
        with self.lock:
            self.recent_morse += sym
            self.recent_morse = self.recent_morse[-60:]
            self.pending_text.append(("symbol", sym))
            if pop:
                self.pending_text.append(("signal", ""))
        self._check_morse_alerts()

    def _on_char(self, morse, text, valid):
        if not valid:
            # Unmapped timing pattern.  Log it for tuning, but never print a
            # character we did not actually decode.
            self._log_event("char_rejected", "", morse)
            return

        with self.lock:
            self.recent_morse += " "
            self.word_buffer += text
            self.pending_text.append(("char", text))
            self.burst_active = True
        self._log_event("char", text, morse)

    def _on_word_gap(self):
        avg_snr = (sum(self.word_snr) / len(self.word_snr)) if self.word_snr else 0.0
        self.word_snr = []
        with self.lock:
            word = self.word_buffer
            self.word_buffer = ""
            self.recent_morse = ""
            if word:
                self.pending_text.append(("space", " "))
        if word:
            self._check_keyword_alerts(word)
            self._log_event("word", word, "")
            self._check_phrasebook(word, avg_snr)

    def _check_phrasebook(self, word, avg_snr):
        """Expand a received short code, or a full phrase, into its meaning."""
        self.rx_words.append(word)
        if avg_snr < self.squelch_db + PHRASE_SNR_MARGIN_DB:
            return
        found = self.book.match(list(self.rx_words))
        if not found:
            return
        entry, consumed = found
        for _ in range(consumed):        # don't re-match the same words
            if self.rx_words:
                self.rx_words.pop()
        with self.lock:
            self.pending_text.append(("expand", entry))
        self._log_event("phrase", entry["phrase"], entry["code"])

    # -------------------------------------------------------------- alerts --
    def _check_keyword_alerts(self, word):
        for kw in self.keywords:
            if kw and kw.upper() in word.upper():
                self._fire_alert(f"Keyword detected: {kw}")

    def _check_morse_alerts(self):
        with self.lock:
            buf = self.recent_morse.replace(" ", "")
        for seq in self.morse_alerts:
            if seq and seq in buf:
                self._fire_alert(f"Morse sequence detected: {seq}")
                with self.lock:
                    self.recent_morse = ""

    def _fire_alert(self, msg):
        with self.lock:
            self.pending_text.append(("alert", msg))
        self._log_event("ALERT", msg, "")
        if HAVE_WINSOUND:
            threading.Thread(
                target=lambda: winsound.Beep(1400, 350),
                daemon=True).start()

    def _add_keyword(self):
        val = self.kw_entry.get().strip()
        if not val:
            return
        if set(val) <= set(".-"):
            self.morse_alerts.append(val)
        else:
            val = val.upper()
            self.keywords.append(val)
        self.kw_list.insert("end", val)
        self.kw_entry.delete(0, "end")
        self._save_config()

    def _del_keyword(self):
        sel = self.kw_list.curselection()
        if not sel:
            return
        val = self.kw_list.get(sel[0])
        self.kw_list.delete(sel[0])
        if val in self.keywords:
            self.keywords.remove(val)
        if val in self.morse_alerts:
            self.morse_alerts.remove(val)
        self._save_config()

    # ------------------------------------------------------ quick phrases ---
    def _add_phrase(self):
        val = (self.ph_entry.get().strip()
               or self.tx_entry.get("1.0", "end").strip())
        if not val:
            return
        val = " ".join(val.upper().split())
        if val in self.phrases:
            return
        self.phrases.append(val)
        self.ph_list.insert("end", val)
        self.ph_entry.delete(0, "end")
        self._save_config()

    def _del_phrase(self):
        sel = self.ph_list.curselection()
        if not sel:
            return
        val = self.ph_list.get(sel[0])
        self.ph_list.delete(sel[0])
        if val in self.phrases:
            self.phrases.remove(val)
        self._save_config()

    def _send_phrase(self):
        sel = self.ph_list.curselection()
        if not sel:
            return
        self.transmit(self.ph_list.get(sel[0]))

    # ------------------------------------------------------------ transmit --
    def _build_tx_wave(self, text, wpm, freq):
        """Render the message and record when each character starts.

        Returns (wave, marks) where marks is [(char, morse, start_seconds)].
        The marks are what drive the follow-along highlight during playback.
        """
        dit = 1.2 / wpm  # seconds per dit (PARIS standard)
        srate = SAMPLE_RATE
        ramp_n = int(0.005 * srate)
        ramp = 0.5 * (1 - np.cos(np.pi * np.arange(ramp_n) / ramp_n))

        def tone(dur):
            t = np.arange(int(dur * srate)) / srate
            w = 0.8 * np.sin(2 * np.pi * freq * t)
            if len(w) > 2 * ramp_n:
                w[:ramp_n] *= ramp
                w[-ramp_n:] *= ramp[::-1]
            return w

        def silence(dur):
            return np.zeros(int(dur * srate))

        parts, marks = [], []
        total = 0

        def add(arr):
            nonlocal total
            parts.append(arr)
            total += len(arr)

        words = text.upper().split()
        for wi, word in enumerate(words):
            for ch in word:
                code = TEXT_TO_MORSE.get(ch)
                if not code:
                    continue
                marks.append((ch, code, total / srate))
                for sym in code:
                    add(tone(dit if sym == "." else 3 * dit))
                    add(silence(dit))
                add(silence(2 * dit))            # char gap totals 3 dits
            if wi < len(words) - 1:
                marks.append((" ", "", total / srate))
                add(silence(4 * dit))            # word gap totals 7 dits
        if not marks:
            return None, []
        return np.concatenate(parts).astype(np.float32), marks

    def transmit(self, text=None):
        if sd is None or self.tx_active:
            return
        if text is None:
            text = self.tx_entry.get("1.0", "end").strip()
        if not text:
            return
        try:
            wpm = float(self.tx_wpm.get())
            freq = float(self.tx_freq.get())
        except ValueError:
            wpm, freq = 15.0, 700.0
        # Never send below what the receiver listens to (typed values can
        # get past the Spinbox limits).
        freq = min(max(freq, FREQ_MIN), FREQ_MAX)
        wave, marks = self._build_tx_wave(text, wpm, freq)
        if wave is None:
            return

        self.last_tx = text
        self.tx_entry.delete("1.0", "end")      # ready for the next message
        self.btn_resend.config(state="normal")
        self.tx_active = True
        self.btn_tx.config(state="disabled")
        self.status_lbl.config(text="TRANSMITTING", fg="#f0a35e")
        self._log_event("tx", text, "")

        # If we are sending a codebook shorthand, spell out what it means so
        # the sender can confirm the right one went out.
        known = self.book.by_code.get(text.strip().upper())
        if known:
            self.expand_lbl.config(
                text=f"TX {known['code']} = {known['phrase']}"
                     + (f"  —  {known['meaning']}"
                        if known["meaning"] else ""))

        # Header only.  The message body is revealed character by character
        # as each one actually goes out over the speaker.
        self.text.insert("end", "\n>> TX: ", "tx")
        self.text.see("end")
        self.tx_marks = marks
        self.tx_i = 0
        self.tx_now_lbl.config(text="")

        def _play():
            try:
                self.tx_t0 = time.monotonic()
                sd.play(wave, SAMPLE_RATE)
                sd.wait()
            except Exception:
                pass
            # brief tail so mic echo of the last tone dies out
            time.sleep(0.3)
            self.tx_active = False
            self.after(0, self._tx_done)

        threading.Thread(target=_play, daemon=True).start()
        self.after(20, self._tx_reveal_tick)

    def _tx_reveal_tick(self):
        """Advance the highlight to whichever character is on the air now.

        Driven off wall-clock elapsed time rather than a chain of scheduled
        callbacks, so it self-corrects instead of accumulating timer drift.
        """
        if not self.tx_active:
            return
        elapsed = time.monotonic() - self.tx_t0
        while (self.tx_i < len(self.tx_marks)
               and self.tx_marks[self.tx_i][2] <= elapsed):
            ch, code, _ = self.tx_marks[self.tx_i]
            self.tx_i += 1
            self.text.tag_remove("txcur", "1.0", "end")
            start = self.text.index("end-1c")
            self.text.insert("end", ch, ("tx", "txcur"))
            self.text.tag_add("tx", start, "end-1c")
            self.text.see("end")
            self.tx_now_lbl.config(
                text=f"{ch}  {code}" if ch != " " else "\u00b7 \u00b7 \u00b7")
            self.symbol_lbl.config(text=code)
        self.after(20, self._tx_reveal_tick)

    def _entry_return(self, event):
        """Enter transmits, Shift+Enter inserts a newline."""
        if event.state & 0x0001:      # Shift held
            return None
        self.transmit()
        return "break"

    def resend(self):
        if self.last_tx:
            self.transmit(self.last_tx)

    def stop_tx(self):
        if sd is not None:
            try:
                sd.stop()
            except Exception:
                pass

    def _tx_done(self):
        self.text.tag_remove("txcur", "1.0", "end")
        self.text.insert("end", "\n", "tx")
        self.text.see("end")
        self.tx_now_lbl.config(text="")
        self.tx_marks = []
        self.btn_tx.config(state="normal")
        self.status_lbl.config(
            text="LISTENING" if self.running else "Idle",
            fg="#7CFC9A" if self.running else "#8b98a5")

    # ----------------------------------------------------------- dictation --
    def toggle_dictation(self):
        if self.dictating:
            self.stop_dictation()
        else:
            self.start_dictation()

    def start_dictation(self):
        if sr is None:
            messagebox.showerror(
                "Missing dependency",
                "Speech recognition is not installed.\n\nRun:\n"
                'D:\\dev\\morse\\venv\\Scripts\\python.exe -m pip install '
                "SpeechRecognition")
            return
        if not self.running:
            messagebox.showinfo(
                "Start listening first",
                "Click Start Listening so the microphone is open, "
                "then use Dictate.")
            return
        with self.lock:
            self.dict_buffer = []
        self.dictating = True
        self.dict_speech_seen = False
        self.dict_silence_start = None
        self.btn_mic.config(text="\u23F9\nStop", bg="#5c2323", fg="#ffd9d9")
        self.dict_lbl.config(text="Listening... speak now")

    def stop_dictation(self):
        if not self.dictating:
            return
        self.dictating = False
        self.btn_mic.config(text="\U0001F3A4\nDictate", bg="#1c242c",
                            fg="#c9d4de")
        self.dict_lbl.config(text="Transcribing...")
        with self.lock:
            blocks = self.dict_buffer
            self.dict_buffer = []
        if not blocks:
            self.dict_lbl.config(text="Nothing heard")
            self.after(2000, lambda: self.dict_lbl.config(text=""))
            return
        audio = np.concatenate(blocks)
        threading.Thread(target=self._transcribe, args=(audio,),
                         daemon=True).start()

    def _transcribe(self, audio):
        try:
            pcm = np.clip(audio, -1.0, 1.0)
            pcm = (pcm * 32767).astype(np.int16).tobytes()
            rec = sr.Recognizer()
            data = sr.AudioData(pcm, SAMPLE_RATE, 2)
            text = rec.recognize_google(data)
        except sr.UnknownValueError:
            self.after(0, lambda: self._dict_result(None,
                                                    "Could not understand"))
            return
        except sr.RequestError:
            self.after(0, lambda: self._dict_result(
                None, "No internet / service error"))
            return
        except Exception:
            self.after(0, lambda: self._dict_result(None, "Dictation failed"))
            return
        self.after(0, lambda: self._dict_result(text, None))

    def _dict_result(self, text, error):
        if error:
            self.dict_lbl.config(text=error)
            self.after(3000, lambda: self.dict_lbl.config(text=""))
            return
        existing = self.tx_entry.get("1.0", "end").strip()
        joiner = " " if existing else ""
        self.tx_entry.insert("end", joiner + text.upper())
        self.tx_entry.focus_set()
        self.dict_lbl.config(text="Review, then press Enter")
        self.after(4000, lambda: self.dict_lbl.config(text=""))

    # ------------------------------------------------------------- logging --
    def _log_event(self, event, text, morse):
        with self.lock:
            freq = self.live_freq
            snr = self.live_snr
        row = [datetime.now().isoformat(timespec="milliseconds"), event,
               text, morse, f"{freq:.1f}", f"{self.decoder.wpm:.1f}",
               f"{snr:.1f}", f"{self.decoder.confidence:.1f}"]
        try:
            with open(self.log_path, "a", newline="", encoding="utf-8") as f:
                csv.writer(f).writerow(row)
        except OSError:
            pass

    # ----------------------------------------------------------- GUI tick ---
    def _gui_tick(self):
        with self.lock:
            events = self.pending_text
            self.pending_text = []
            freq, snr, tone = self.live_freq, self.live_snr, self.tone_state
            peak = self.peak_freq
            snr_hist = list(self.snr_history)
            conf_hist = list(self.conf_history)
            wpm_hist = list(self.wpm_history)
            raw = self.recent_morse[-70:]

        for kind, payload in events:
            if kind == "char":
                self.text.insert("end", payload)
            elif kind == "space":
                self.text.insert("end", " ")
            elif kind == "signal":
                # First real character of a receive burst: get in front of
                # whatever the user is doing, regardless of Always on Top.
                self.status_lbl.config(text="SIGNAL", fg="#7CFC9A")
                self._pop_to_front()
            elif kind == "expand":
                # Annotate, never substitute.  If the match was a false
                # positive the operator still sees exactly what came in.
                self.text.insert("end",
                                 f"\n   = {payload['phrase']}", "expand")
                if payload["meaning"]:
                    self.text.insert("end",
                                     f"\n     ({payload['meaning']})",
                                     "meaning")
                self.text.insert("end", "\n")
                self.expand_lbl.config(
                    text=f"{payload['code']} = {payload['phrase']}"
                         + (f"  —  {payload['meaning']}"
                            if payload["meaning"] else ""))
            elif kind == "alert":
                self.text.insert("end", f"\n[{payload}]\n", "alert")
                self.status_lbl.config(text="ALERT", fg="#ff5c5c")
                self._pop_to_front()
                self.after(2500, lambda: self.status_lbl.config(
                    text="LISTENING" if self.running else "Stopped",
                    fg="#7CFC9A" if self.running else "#8b98a5"))
            if kind in ("char", "space", "alert", "expand"):
                self.text.see("end")

        if events:
            # An unbounded Text widget is what turned a noisy session into a
            # frozen window: every insert/scroll on a multi-thousand-line
            # widget gets slower, and a stuck decoder floods this every 60ms.
            # Trim from the top once it grows past a working scrollback.
            line_count = int(self.text.index("end-1c").split(".")[0])
            if line_count > MAX_TEXT_LINES:
                self.text.delete("1.0", f"{line_count - MAX_TEXT_LINES}.0")

        # Bright when the gate is open, dim when it is only the loudest thing
        # in the band - that dim reading is how you tell "signal present but
        # not passing squelch" from "nothing there at all".
        if tone and freq:
            self.freq_lbl.config(text=f"{freq:.0f} Hz", fg="#e8eef4")
        elif time.monotonic() - self.below_band_t < BELOW_BAND_HOLD_S:
            self.freq_lbl.config(text=f"< {FREQ_MIN} Hz", fg="#5c6a76")
        elif peak:
            self.freq_lbl.config(text=f"{peak:.0f} Hz", fg="#5c6a76")
        else:
            self.freq_lbl.config(text="--- Hz", fg="#5c6a76")
        self.wpm_lbl.config(text=f"{self.decoder.wpm:.0f} WPM")
        self.snr_lbl.config(text=f"{snr:.1f} dB")
        self.conf_lbl.config(text=f"{self.decoder.confidence:.0f} %")
        self.tone_lbl.config(text="ON" if tone else "OFF",
                             fg="#7CFC9A" if tone else "#5c6a76")
        if not self.tx_active:
            self.symbol_lbl.config(text=raw)

        self._draw_perf(snr_hist, conf_hist, wpm_hist)
        self.after(60, self._gui_tick)

    def _draw_perf(self, snr, conf, wpm):
        c = self.canvas
        c.delete("all")
        w = c.winfo_width() or 400
        h = c.winfo_height() or 160
        # grid
        for frac in (0.25, 0.5, 0.75):
            y = h * frac
            c.create_line(0, y, w, y, fill="#1c242c")
        # squelch reference line on the SNR scale
        y = h - min(self.squelch_db / 40.0, 1.0) * (h - 6) - 3
        c.create_line(0, y, w, y, fill="#3a4b3f", dash=(4, 3))

        def plot(series, color, vmax):
            if len(series) < 2:
                return
            n = len(series)
            pts = []
            for i, v in enumerate(series):
                x = w * i / (n - 1)
                yy = h - min(v / vmax, 1.0) * (h - 6) - 3
                pts.extend([x, yy])
            c.create_line(*pts, fill=color, width=2, smooth=True)

        plot(snr, "#7CFC9A", 40.0)     # SNR scaled to 40 dB
        plot(conf, "#f0a35e", 100.0)   # confidence 0-100
        plot(wpm, "#5eb1f0", 40.0)     # WPM scaled to 40

    def _toggle_topmost(self):
        self.attributes("-topmost", self.topmost_var.get())

    def _set_opacity(self, val):
        try:
            self.attributes("-alpha", float(val) / 100.0)
        except Exception:
            pass

    def _pop_to_front(self):
        """Force the window in front of whatever currently has focus.

        Windows normally refuses SetForegroundWindow from a background
        process.  Attaching to the foreground window's input thread first
        lifts that restriction, which is what makes this work even when the
        user is full-screen in another app.
        """
        try:
            self.deiconify()
            self.attributes("-topmost", True)
            self.lift()
            self.update_idletasks()
        except Exception:
            pass

        if HAVE_CTYPES:
            try:
                user32 = ctypes.windll.user32
                kernel32 = ctypes.windll.kernel32
                hwnd = int(self.wm_frame(), 16)
                user32.ShowWindow(hwnd, 9)              # SW_RESTORE
                fg = user32.GetForegroundWindow()
                other = user32.GetWindowThreadProcessId(fg, None)
                mine = kernel32.GetCurrentThreadId()
                if other and other != mine:
                    user32.AttachThreadInput(other, mine, True)
                    user32.BringWindowToTop(hwnd)
                    user32.SetForegroundWindow(hwnd)
                    user32.AttachThreadInput(other, mine, False)
                else:
                    user32.BringWindowToTop(hwnd)
                    user32.SetForegroundWindow(hwnd)
            except Exception:
                pass

        if not self.topmost_var.get():
            self.after(4000, lambda: self.attributes(
                "-topmost", self.topmost_var.get()))

    def _clear_text(self):
        self.text.delete("1.0", "end")

    def _on_close(self):
        self.stop()
        self._save_config()
        self.destroy()


if __name__ == "__main__":
    app = MorseDashboard()
    app.mainloop()
