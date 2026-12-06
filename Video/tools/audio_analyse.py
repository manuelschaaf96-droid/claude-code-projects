#!/usr/bin/env python3
"""Messen statt hören: Tonspur eines Videos mit ffmpeg auswerten (nur Standardbibliothek).

Aufruf:  python3 -I tools/audio_analyse.py <video-oder-audio> [--json]

Ausgabe:
  - Gesamtlautstärke (LUFS) und Dynamik (LRA)
  - Lautstärke pro Sekunde als Textbalken
  - Stille und abrupte Abfälle (z. B. Musikstopp bei der Pointe)
  - Klanghelligkeit (Spektralschwerpunkt)
  - grobe Tempo-Schätzung (BPM) aus dem Energieverlauf

Grenzen: Stimme und Musik lassen sich nicht trennen, Songs werden nicht erkannt,
das Tempo ist eine Schätzung und bei Sprache ohne Musik unzuverlässig.
"""
import array
import json
import math
import os
import re
import subprocess
import sys
import tempfile


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def has_audio(path):
    r = run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
             "stream=codec_type", "-of", "csv=p=0", path])
    return "audio" in r.stdout


def loudness(path, tmp):
    mfile = os.path.join(tmp, "m.txt")
    r = run(["ffmpeg", "-nostats", "-i", path, "-vn", "-af",
             f"ebur128=metadata=1,ametadata=mode=print:key=lavfi.r128.M:file={mfile}",
             "-f", "null", "-"])
    summ = r.stderr.split("Summary:")[-1]
    i = re.search(r"I:\s+(-?[\d.]+)\s+LUFS", summ)
    lra = re.search(r"LRA:\s+([\d.]+)\s+LU", summ)
    times, vals = [], []
    t = None
    if os.path.exists(mfile):
        for line in open(mfile):
            m = re.search(r"pts_time:([\d.]+)", line)
            if m:
                t = float(m.group(1))
                continue
            m = re.search(r"lavfi.r128.M=(-?[\d.inf]+)", line)
            if m and t is not None:
                v = -70.0 if "inf" in m.group(1) else float(m.group(1))
                times.append(t)
                vals.append(max(v, -70.0))
    return (float(i.group(1)) if i else None, float(lra.group(1)) if lra else None,
            times, vals)


def per_second(times, vals):
    buckets = {}
    for t, v in zip(times, vals):
        buckets.setdefault(int(t), []).append(v)
    return [(s, sum(x) / len(x)) for s, x in sorted(buckets.items())]


def silences(path):
    r = run(["ffmpeg", "-nostats", "-i", path, "-vn", "-af",
             "silencedetect=noise=-50dB:d=0.3", "-f", "null", "-"])
    starts = [float(x) for x in re.findall(r"silence_start:\s*([\d.]+)", r.stderr)]
    ends = re.findall(r"silence_end:\s*([\d.]+)", r.stderr)
    out = []
    for k, s in enumerate(starts):
        e = float(ends[k]) if k < len(ends) else None
        out.append((s, e))
    return out


def drops(secs):
    """Sekunden, in denen die Lautstärke um >= 15 LU gegenüber der Vorsekunde fällt."""
    out = []
    for (s0, v0), (s1, v1) in zip(secs, secs[1:]):
        if v0 > -35 and v0 - v1 >= 15:
            out.append((s1, v0, v1))
    return out


def centroid(path, tmp):
    cfile = os.path.join(tmp, "c.txt")
    run(["ffmpeg", "-nostats", "-i", path, "-vn", "-ac", "1", "-af",
         f"aspectralstats=measure=centroid,ametadata=mode=print:key=lavfi.aspectralstats.1.centroid:file={cfile}",
         "-f", "null", "-"])
    vals = []
    if os.path.exists(cfile):
        for line in open(cfile):
            m = re.search(r"centroid=([\d.]+)", line)
            if m and float(m.group(1)) > 0:
                vals.append(float(m.group(1)))
    return sum(vals) / len(vals) if vals else None


def tempo(path):
    sr = 8000
    r = subprocess.run(["ffmpeg", "-nostats", "-v", "error", "-i", path, "-vn", "-ac", "1",
                        "-ar", str(sr), "-f", "s16le", "-"], capture_output=True)
    pcm = array.array("h")
    pcm.frombytes(r.stdout[: len(r.stdout) // 2 * 2])
    hop = sr // 100  # 10 ms
    env = []
    for k in range(0, len(pcm) - hop, hop):
        seg = pcm[k:k + hop]
        env.append(math.sqrt(sum(x * x for x in seg) / hop))
    if len(env) < 600:
        return None
    flux = [max(0.0, b - a) for a, b in zip(env, env[1:])]
    mean = sum(flux) / len(flux)
    flux = [x - mean for x in flux]
    best, best_bpm = None, None
    for bpm in range(60, 181):
        lag = 6000.0 / bpm  # in 10-ms-Schritten
        l0 = int(lag)
        frac = lag - l0
        acc = 0.0
        n = len(flux) - l0 - 1
        for k in range(n):
            acc += flux[k] * ((1 - frac) * flux[k + l0] + frac * flux[k + l0 + 1])
        acc /= n
        # sanfte Bevorzugung des Bereichs 80-160 BPM gegen Oktavfehler
        weight = 1.0 if 80 <= bpm <= 160 else 0.85
        score = acc * weight
        if best is None or score > best:
            best, best_bpm = score, bpm
    var = sum(x * x for x in flux) / len(flux)
    strength = best / var if var else 0
    return best_bpm, strength


def bar(v):
    n = max(0, int((v + 60) / 2))  # -60 LUFS = leer, 0 LUFS = 30 Zeichen
    return "#" * min(n, 30)


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    path = sys.argv[1]
    as_json = "--json" in sys.argv
    if not os.path.exists(path):
        print("Datei nicht gefunden:", path)
        sys.exit(1)
    if not has_audio(path):
        print("Keine Tonspur gefunden.")
        sys.exit(0)
    with tempfile.TemporaryDirectory() as tmp:
        integrated, lra, times, vals = loudness(path, tmp)
        secs = per_second(times, vals)
        sil = silences(path)
        cen = centroid(path, tmp)
    tp = tempo(path)
    res = {
        "lufs_gesamt": integrated, "lra": lra,
        "sekunden": [(s, round(v, 1)) for s, v in secs],
        "stille": sil, "abfaelle": drops(secs),
        "klanghelligkeit_hz": round(cen) if cen else None,
        "tempo_bpm": tp[0] if tp else None,
        "tempo_staerke": round(tp[1], 2) if tp else None,
    }
    if as_json:
        print(json.dumps(res, indent=1))
        return
    print(f"Gesamtlautstärke: {integrated} LUFS   Dynamik (LRA): {lra} LU")
    print("  (Instagram-typisch laut: etwa -14 bis -10 LUFS; unter -20 wirkt leise)")
    if cen:
        art = "dunkel/bassig" if cen < 1200 else "mittig" if cen < 2500 else "hell/höhenreich"
        print(f"Klanghelligkeit: {round(cen)} Hz Schwerpunkt ({art})")
    if tp:
        zuver = "deutlich" if tp[1] > 0.25 else "schwach" if tp[1] > 0.1 else "kaum erkennbar"
        print(f"Tempo-Schätzung: ca. {tp[0]} BPM (Taktgefühl {zuver}, nur Anhaltspunkt)")
    print("\nLautstärke pro Sekunde (LUFS, momentan):")
    for s, v in secs:
        print(f"  {s:>3d}s {v:6.1f} {bar(v)}")
    print("\nStille (>= 0,3 s unter -50 dB):")
    if sil:
        for s, e in sil:
            print(f"  ab {s:.1f}s bis {'Ende' if e is None else f'{e:.1f}s'}")
    else:
        print("  keine")
    print("\nAbrupte Abfälle (>= 15 LU in 1 s, z. B. Musikstopp):")
    d = drops(secs)
    if d:
        for s, a, b in d:
            print(f"  bei {s}s: {a:.0f} -> {b:.0f} LUFS")
    else:
        print("  keine")


if __name__ == "__main__":
    main()
