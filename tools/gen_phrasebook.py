"""Build phrasebook.json from tools/phrasebook_source.txt.

Source format: '## Category' headers, then 'phrase | meaning' lines (meaning
optional).  Each phrase gets a 2-3 letter code from the initials of its
significant words.  Rules, in order:

  * Codes made only of E and T are rejected.  With no inter-element gap in
    the transmission, "TT" and "I" have the same 1:1 mark:gap ratio and
    cannot be told apart by timing alone.
  * A phrase with only one significant word is spelled into its first
    letters instead of producing a one-letter code.
  * On collision, extend the code with more initials, then with a number.

Usage:
    python tools/gen_phrasebook.py [source] [output]
"""
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEFAULT_SOURCE = os.path.join(HERE, "phrasebook_source.txt")
DEFAULT_OUTPUT = os.path.join(ROOT, "phrasebook.json")

STOP = {"THE", "IS", "ARE", "HAS", "HAVE", "HAD", "AT", "IN", "ON", "OF",
        "A", "AN", "TO", "AND", "IT", "ITS", "BEEN", "BE", "WAS", "WERE",
        "OUR", "WE", "YOU", "WHEN", "WILL", "LETS", "SEE", "THEIR", "HIS"}

MORSE_OK = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 ")


def norm(s):
    s = s.strip().strip('"“”').rstrip(".").upper()
    s = re.sub(r"[^A-Z0-9 ]", " ", s)
    return " ".join(s.split())


def significant(phrase):
    return [w for w in phrase.split() if w not in STOP] or phrase.split()


def parse(path):
    cats, cur = [], None
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            if line.startswith("##"):
                cur = {"name": line[2:].strip(), "entries": []}
                cats.append(cur)
                continue
            phrase, _, meaning = line.partition("|")
            phrase = norm(phrase)
            if phrase:
                cur["entries"].append({"phrase": phrase,
                                       "meaning": meaning.strip()})
    return cats


def dedupe(cats):
    seen = set()
    for c in cats:
        keep = []
        for e in c["entries"]:
            if e["phrase"] not in seen:
                seen.add(e["phrase"])
                keep.append(e)
        c["entries"] = keep
    return [c for c in cats if c["entries"]]


def assign_codes(cats):
    used = {}
    for c in cats:
        for e in c["entries"]:
            words = significant(e["phrase"])
            letters = [w[0] for w in words]
            if len(letters) < 2:
                letters = list(words[0][:3])
            code = "".join(letters[:2])
            if set(code) <= {"E", "T"}:
                extra = ([l for l in letters[2:] if l not in "ET"]
                         + [ch for ch in "".join(words) if ch not in "ET"])
                if extra:
                    code += extra[0]
            if code in used:
                for n in range(3, len(letters) + 1):
                    cand = "".join(letters[:n])
                    if cand not in used:
                        code = cand
                        break
                else:
                    base, n = code, 2
                    while f"{base}{n}" in used:
                        n += 1
                    code = f"{base}{n}"
            used[code] = e["phrase"]
            e["code"] = code
    return cats


def main():
    source = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_SOURCE
    output = sys.argv[2] if len(sys.argv) > 2 else DEFAULT_OUTPUT
    cats = assign_codes(dedupe(parse(source)))

    bad = [e["phrase"] for c in cats for e in c["entries"]
           if not set(e["phrase"]) <= MORSE_OK]
    if bad:
        raise SystemExit(f"not Morse-transmittable: {bad}")

    entries = [e for c in cats for e in c["entries"]]
    codes = [e["code"] for e in entries]
    assert len(codes) == len(set(codes)), "code collision"

    out = {"version": 1, "categories": [
        {"name": c["name"], "entries": [
            {"phrase": e["phrase"], "meaning": e["meaning"],
             "code": e["code"]} for e in c["entries"]]}
        for c in cats]}
    with open(output, "w", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, indent=1, ensure_ascii=False)
    print(f"{len(entries)} phrases in {len(cats)} categories -> {output}")


if __name__ == "__main__":
    main()
