// Round-trip test for the phone app: runs the real ToneGate/MorseDecoder out of
// docs/index.html against simulated AnalyserNode frames (Blackman window,
// magnitude/N in dB, as the Web Audio spec defines) polled on a jittery timer.
//
//   CLEAN  steady tone plus white noise
//   ROOM   tone rings on after key-up, fading smoothly (rate from one recording)
//   ECHO   random reverb as loud as the direct sound - deliberately harsh
//   NOISE  no Morse at all; anything decoded is a false positive
//
// Not a real phone or radio; those still need a manual test.
// Usage: node tools/pwa_test.mjs [--set NAME=value ...] [--every N] [--freq HZ] [--seed N]
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const args = process.argv.slice(2);
const die = (msg) => { console.error("error: " + msg); process.exit(2); };
// A missing value stops the run: a silent default or NaN looks like a decoder result.
const valueAt = (i) => {
  const v = args[i + 1];
  if (v === undefined || v.startsWith("--")) die(`${args[i]} needs a value`);
  return v;
};
const opt = (n, d) => { const i = args.indexOf("--" + n); return i < 0 ? d : valueAt(i); };
const num = (n, d) => {
  const v = Number(opt(n, d));
  if (!Number.isFinite(v) || v <= 0) die(`--${n} needs a positive number`);
  return v;
};
const sets = args.flatMap((a, i) => {
  if (a !== "--set") return [];
  const kv = valueAt(i).split("=");
  if (kv.length !== 2 || !kv[0] || !kv[1]) die("--set needs NAME=value");
  return [kv];
});
const int = (n, d) => {
  const v = num(n, d);
  if (!Number.isInteger(v)) die(`--${n} needs a whole number`);
  return v;
};
const EVERY = int("every", 1), FREQ = num("freq", 700), SEED = int("seed", 7);
const HTML = opt("html", path.join(ROOT, "docs/index.html"));
const SR = 48000, SPEEDS = [15, 20, 25];

// Everything from <script> to the app wiring is plain logic with no DOM use.
let src = fs.readFileSync(HTML, "utf8");
const cut = src.indexOf("const book = new PhraseBook()");
src = src.slice(src.indexOf("<script>") + 8, cut);
for (const [k, v] of sets) {
  const re = new RegExp(`^(const [^;\\n]*?\\b|const )${k} = [^,;\\n]+`, "m");
  if (!re.test(src)) throw new Error("no constant " + k);
  src = src.replace(re, `$1${k} = ${v}`);
}
const app = new Function(src + `
  return { ToneGate, MorseDecoder, TEXT_TO_MORSE, POLL_MS,
    FFT: typeof ANALYSER_FFT === "undefined" ? 2048 : ANALYSER_FFT };`)();

function rngOf(seed) {              // mulberry32 + Box-Muller
  let a = seed >>> 0;
  const u = () => { a = (a + 0x6D2B79F5) | 0; let t = Math.imul(a ^ a >>> 15, 1 | a);
    t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t; return ((t ^ t >>> 14) >>> 0) / 4294967296; };
  return { u, n: () => Math.sqrt(-2 * Math.log(1 - u())) * Math.cos(2 * Math.PI * u()) };
}

function fft(re, im) {
  const n = re.length;
  for (let i = 1, j = 0; i < n; i++) {
    let b = n >> 1; for (; j & b; b >>= 1) j ^= b; j ^= b;
    if (i < j) { [re[i], re[j]] = [re[j], re[i]]; [im[i], im[j]] = [im[j], im[i]]; }
  }
  for (let len = 2; len <= n; len <<= 1) {
    const h = len >> 1;
    for (let k = 0; k < h; k++) {
      const c = Math.cos(-2 * Math.PI * k / len), s = Math.sin(-2 * Math.PI * k / len);
      for (let i = k; i < n; i += len) {
        const j = i + h, x = re[j] * c - im[j] * s, y = re[j] * s + im[j] * c;
        re[j] = re[i] - x; im[j] = im[i] - y; re[i] += x; im[i] += y;
      }
    }
  }
}

// What getFloatFrequencyData/getFloatTimeDomainData would return at sample `end`.
function analyserOf(sig) {
  const N = app.FFT, win = Float64Array.from({ length: N }, (_, i) =>
    0.42 - 0.5 * Math.cos(2 * Math.PI * i / N) + 0.08 * Math.cos(4 * Math.PI * i / N));
  const db = new Float32Array(N / 2), td = new Float32Array(N);
  const re = new Float64Array(N), im = new Float64Array(N);
  return (end) => {
    for (let i = 0; i < N; i++) {
      td[i] = end - N + i >= 0 ? sig[end - N + i] : 0; re[i] = td[i] * win[i]; im[i] = 0;
    }
    fft(re, im);
    for (let i = 0; i < N / 2; i++) db[i] = 20 * Math.log10(Math.hypot(re[i], im[i]) / N + 1e-12);
    return [db, td];
  };
}

function decode(sig, sr, seed) {
  const r = rngOf(seed + 99), words = [], frame = analyserOf(sig); let cur = "";
  const gate = new app.ToneGate(sr, app.FFT, 16.0);
  const dec = new app.MorseDecoder((m, t, ok) => { if (ok) cur += t; },
    () => { if (cur) words.push(cur); cur = ""; });
  for (let k = 1; ; k++) {          // timer fires 0-4 ms late
    let end = Math.floor((k * app.POLL_MS + 4 * r.u()) * sr / 1000);
    end -= end % 128;               // audio clock advances in 128-frame steps
    if (end > sig.length) break;
    const { toneOn } = gate.process(...frame(end), end / sr);
    dec.update(toneOn, end / sr);
  }
  if (cur) words.push(cur);
  return words;
}

function cw(text, wpm, fade) {      // fade dB/ms after key-up; Infinity = clean
  const dit = 1.2 / wpm, segs = [[0, 0.4]];
  for (const word of text.split(" ")) {
    for (const ch of word) {
      for (const s of app.TEXT_TO_MORSE[ch] || "") segs.push([1, s === "." ? dit : 3 * dit], [0, dit]);
      segs.push([0, 2 * dit]);
    }
    segs.push([0, 4 * dit]);
  }
  segs.push([0, 1.0]);
  const out = []; let since = Infinity;
  for (const [on, d] of segs) for (let i = 0, n = Math.floor(d * SR); i < n; i++) {
    since = on ? 0 : since + 1;
    const env = on ? 1 : (fade === Infinity || since === Infinity ? 0 : 10 ** (-fade * since * 1000 / SR / 20));
    out.push(0.3 * env * Math.sin(2 * Math.PI * FREQ * out.length / SR));
  }
  return Float64Array.from(out);
}
function noisy(sig, sd, r) { return sig.map(v => v + sd * r.n()); }
function echo(sig, r, energy = 1.0, rt60 = 0.2) {
  const n = Math.floor(rt60 * SR), h = new Float64Array(n); let e = 0, peak = 0;
  for (let i = 0; i < n; i++) { h[i] = r.n() * Math.exp(-6.9 * i / n); e += h[i] * h[i]; }
  const g = Math.sqrt(energy / e);
  let L = 1; while (L < sig.length + n) L <<= 1;
  const a = new Float64Array(L), ai = new Float64Array(L), b = new Float64Array(L), bi = new Float64Array(L);
  a.set(sig); for (let i = 0; i < n; i++) b[i] = h[i] * g; b[0] += 1;
  fft(a, ai); fft(b, bi);
  for (let i = 0; i < L; i++) { const x = a[i] * b[i] - ai[i] * bi[i]; ai[i] = -(a[i] * bi[i] + ai[i] * b[i]); a[i] = x; }
  fft(a, ai);
  const out = a.slice(0, sig.length).map(v => v / L);
  for (const v of out) peak = Math.max(peak, Math.abs(v));
  return out.map(v => v * 0.3 / peak);
}

if (opt("npy")) {                   // decode a saved float32 .npy recording
  for (const f of opt("npy").split(",")) {
    const b = fs.readFileSync(f), off = 10 + b.readUInt16LE(8);
    console.log(path.basename(f), JSON.stringify(decode(new Float32Array(b.buffer.slice(b.byteOffset + off)), 44100, SEED).join(" ")));
  }
  process.exit(0);
}

const book = JSON.parse(fs.readFileSync(path.join(ROOT, "docs/phrasebook.json"), "utf8"));
const codes = book.categories.flatMap(c => c.entries.map(e => e.code)).filter((_, i) => i % EVERY === 0);
const CH = {
  CLEAN: (t, w, r) => noisy(cw(t, w, Infinity), 0.01, r),
  ROOM: (t, w, r) => noisy(cw(t, w, 0.41), 0.002, r),
  ECHO: (t, w, r) => noisy(echo(cw(t, w, Infinity), r), 0.002, r),
};
// Exits 1 below these, set under the measured scores.  Recovery is only judged
// on a full run; a few codes are too small a sample.
const FLOOR = { CLEAN: [0.97, 0.97, 0.97], ROOM: [0.97, 0.97, 0.97], ECHO: [0.8, 0.7, 0.6] };
const failed = [];
for (const [label, make] of Object.entries(CH)) {
  const res = SPEEDS.map((w, si) => {
    const r = rngOf(SEED), bad = [];
    let ok = 0;
    codes.forEach((c, i) => { const g = decode(make(c, w, r), SR, SEED + i);
      if (g.length === 1 && g[0] === c) ok++; else bad.push(c + ">" + g.join("_")); });
    if (args.includes("-v")) console.log("   ", label, w, bad.slice(0, 12).join("  "));
    if (EVERY === 1 && ok < FLOOR[label][si] * codes.length) failed.push(`${label}@${w}`);
    return `${w}wpm ${ok}/${codes.length}`;
  });
  console.log(label.padEnd(6), res.join("  "));
}
const r = rngOf(SEED + 1); let fp = 0;
for (const sd of [0.003, 0.005, 0.008, 0.01, 0.05, 0.2]) fp += decode(noisy(new Float64Array(30 * SR), sd, r), SR, SEED).join("").length;
const hum = Float64Array.from({ length: 30 * SR }, (_, i) =>
  0.02 * (Math.sin(2 * Math.PI * 258 * i / SR) + 0.5 * Math.sin(2 * Math.PI * 516 * i / SR)));
fp += decode(noisy(hum, 0.01, r), SR, SEED).join("").length;
console.log("NOISE ", `${fp} false characters in 210 s`);
// Synthetic speech: drifting pitch, harmonics shaped by formants, syllables.
let ph = 0;
const voice = Float64Array.from({ length: 60 * SR }, (_, i) => {
  const t = i / SR, syl = Math.floor(t / 0.22), f0 = 110 + 60 * Math.abs(Math.sin(syl * 1.7)) + 6 * Math.sin(31 * t);
  ph += 2 * Math.PI * f0 / SR;
  let v = 0;
  for (let k = 1; k < 18; k++) { const f = k * f0;
    v += Math.sin(k * ph) * (Math.exp(-(((f - 500 - 250 * Math.sin(syl)) / 130) ** 2)) + 0.6 * Math.exp(-(((f - 1300) / 200) ** 2)) + 0.05); }
  return 0.1 * v * (t % 0.22 < 0.15 && syl % 7 ? 1 : 0);
});
// A hummed or rounded vowel puts most energy in the fundamental: a voice like
// this read 0.77-0.87 purity in a real room and fooled the gate.  Its pitch
// (330-650 Hz) straddles FREQ_MIN: the part above it must be stopped by the
// switch-on purity rule, not the frequency floor.
let ph2 = 0;
const hum2 = Float64Array.from({ length: 60 * SR }, (_, i) => {
  const t = i / SR, syl = Math.floor(t / 0.3), f0 = 330 + 320 * Math.abs(Math.sin(syl * 2.3)) + 4 * Math.sin(29 * t);
  ph2 += 2 * Math.PI * f0 / SR;
  const v = Math.sin(ph2) + 0.3 * Math.sin(2 * ph2 + 0.5) + 0.12 * Math.sin(3 * ph2);
  return 0.05 * v * (t % 0.3 < 0.2 && syl % 5 ? 1 : 0);
});
const vw = [[voice, 1], [voice, 0.1], [hum2, 1], [hum2, 0.2]].map(([v, g]) =>
  decode(noisy(v.map(x => x * g), 0.003, r), SR, SEED).join(" ")).join(" ").trim();
console.log("VOICE ", `${vw.replace(/ /g, "").length} false characters in 240 s`, vw.slice(0, 60));
if (fp) failed.push("NOISE");
if (vw) failed.push("VOICE");
// A quieter mark after a delayed poll must be picked up at once.
const stall = Float64Array.from({ length: 2 * SR }, (_, i) => {
  const t = i / SR;
  return (t < 0.5 ? 0.3 : t < 1.1 ? 0 : 0.03) * Math.sin(2 * Math.PI * FREQ * t) + 0.0005 * r.n();
});
const sf = analyserOf(stall), sg = new app.ToneGate(SR, app.FFT, 16.0);
let onAt = null;
for (let t = 0.01; t < 2; t = t > 0.6 && t < 1.05 ? 1.1 : t + 0.01)
  if (sg.process(...sf(Math.floor(t * SR)), t).toneOn && t > 1.1 && onAt === null) onAt = t;
const lag = onAt === null ? Infinity : Math.round((onAt - 1.1) * 1000);
console.log("STALL ", `quieter mark detected after ${lag} ms`);
if (lag > 80) failed.push("STALL");
// The meter must say "below the band" for a 450 Hz tone and never for 700 Hz.
const below = (f) => {
  const sig = Float64Array.from({ length: 2 * SR }, (_, i) => 0.05 * Math.sin(2 * Math.PI * f * i / SR) + 0.002 * r.n());
  const fr = analyserOf(sig), g = new app.ToneGate(SR, app.FFT, 16.0); let hit = 0, n = 0;
  for (let t = 0.05; t < 2; t += 0.01, n++) { g.process(...fr(Math.floor(t * SR)), t); hit += g.belowBand; }
  return hit / n;
};
const [lo450, hi700] = [below(450), below(700)];
console.log("BELOW ", `450 Hz flagged in ${Math.round(100 * lo450)}% of polls, 700 Hz in ${Math.round(100 * hi700)}%`);
if (lo450 < 0.9 || hi700 > 0) failed.push("BELOW");
if (failed.length) { console.error("FAILED: " + failed.join(", ")); process.exit(1); }
