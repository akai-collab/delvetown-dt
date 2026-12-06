#!/usr/bin/env python3
"""Hear a track: onsets, low-band hits, tempo, silences, sections.

Local compute only; writes JSON and prints a compact summary.

    python3 audio-hear.py track.wav [--json out.json]
"""
import json
import sys
import wave

import numpy as np
from scipy.ndimage import uniform_filter1d
from scipy.signal import butter, find_peaks, sosfilt

SR_TARGET = 24000
HOP = 128            # 5.33 ms at 24 kHz
N_FFT = 1024


def load(path):
    with wave.open(path, 'rb') as w:
        nch, sw, sr, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if sw != 2:
        raise SystemExit(f'expected 16-bit PCM, got {sw*8}-bit')
    a = np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32768.0
    if nch > 1:
        a = a.reshape(-1, nch).mean(axis=1)
    if sr != SR_TARGET:
        idx = np.linspace(0, len(a) - 1, int(len(a) * SR_TARGET / sr))
        a = np.interp(idx, np.arange(len(a)), a).astype(np.float32)
        sr = SR_TARGET
    return a, sr


def stft(a, sr, hop=HOP, win=N_FFT):
    pad = np.pad(a, (win // 2, win // 2))
    nf = 1 + (len(pad) - win) // hop
    idx = np.arange(win)[None, :] + hop * np.arange(nf)[:, None]
    w = np.hanning(win).astype(np.float32)
    return np.abs(np.fft.rfft(pad[idx] * w, axis=1))


def onset_env(S, sr):
    L = np.log1p(10.0 * S)
    flux = np.maximum(0.0, np.diff(L, axis=0)).sum(axis=1)
    env = uniform_filter1d(flux, 3)
    return env, sr / HOP


def hits(env, fps, pctl=80, min_gap=0.075):
    base = uniform_filter1d(env, int(0.4 * fps))
    score = np.maximum(env - base, 0)
    thr = np.percentile(score, pctl)
    pk, _ = find_peaks(score, height=thr, distance=int(min_gap * fps))
    return pk, score


def band_env(a, sr, lo, hi, hop_s=0.02):
    sos = butter(4, [lo / (sr / 2), hi / (sr / 2)], btype='band', output='sos')
    x = sosfilt(sos, a)
    hop = max(1, int(sr * hop_s))
    n = len(x) // hop
    rms = np.array([np.sqrt(np.mean(x[i * hop:(i + 1) * hop] ** 2) + 1e-12) for i in range(n)])
    return rms, hop_s


def low_hits(rms, hop_s, min_gap=0.14):
    s = uniform_filter1d(rms, 3)
    base = uniform_filter1d(s, int(0.5 / hop_s))
    score = np.maximum(s - base, 0)
    thr = np.percentile(score, 60)
    pk, _ = find_peaks(score, height=thr, distance=int(min_gap / hop_s))
    return pk * hop_s, score


def tempo(env, fps, lo=50, hi=210):
    e = env - env.mean()
    ac = np.correlate(e, e, mode='full')[len(e) - 1:]
    ac = ac / (ac[0] + 1e-9)
    lag_lo, lag_hi = int(fps * 60 / hi), int(fps * 60 / lo)
    seg = ac[lag_lo:lag_hi]
    lag = lag_lo + int(np.argmax(seg))
    return 60 * fps / lag, float(ac[lag])


def tempo_map(env, fps, win=12.0, step=6.0):
    out, n = [], len(env) / fps
    t = 0.0
    while t + win <= n:
        bpm, conf = tempo(env[int(t * fps):int((t + win) * fps)], fps)
        out.append((round(t, 1), round(bpm, 1), round(conf, 2)))
        t += step
    return out


def tempo_changes(tmap, jump=2.5):
    marks = []
    for (t0, b0, c0), (t1, b1, c1) in zip(tmap, tmap[1:]):
        if c0 > 0.15 and c1 > 0.15 and abs(b1 - b0) > jump:
            marks.append((round(t1, 1), round(b0, 1), round(b1, 1)))
    return marks


def levels(a, sr, hop_s=0.05):
    hop = int(sr * hop_s)
    n = len(a) // hop
    rms = np.array([np.sqrt(np.mean(a[i * hop:(i + 1) * hop] ** 2) + 1e-12) for i in range(n)])
    return 20 * np.log10(rms + 1e-9), hop_s


def silences(db, hop_s, drop=15.0, min_len=0.35):
    thr = np.median(db) - drop
    quiet = db < thr
    segs, i, n = [], 0, len(db)
    while i < n:
        if quiet[i]:
            j = i
            while j < n and quiet[j]:
                j += 1
            if (j - i) * hop_s >= min_len:
                segs.append((round(i * hop_s, 2), round(j * hop_s, 2)))
            i = j
        else:
            i += 1
    return segs, round(float(thr), 1)


def section_marks(S, sr, block_s=2.0, hop=HOP):
    """Novelty: cosine distance between mean log-mel spectra of adjacent blocks."""
    freqs = np.fft.rfftfreq(N_FFT, 1 / sr)
    bands = np.array([20, 60, 120, 250, 500, 1000, 2000, 4000, 8000, 12000])
    L = np.log1p(10.0 * S)
    feats = []
    per_block = int(block_s / (hop / sr))
    for b in range(0, len(S) - per_block, per_block):
        seg = L[b:b + per_block]
        row = []
        for lo, hi in zip(bands, bands[1:]):
            m = (freqs >= lo) & (freqs < hi)
            row.append(float(seg[:, m].mean()) if m.any() else 0.0)
        feats.append(row)
    F = np.array(feats)
    if len(F) < 3:
        return []
    F = F / (np.linalg.norm(F, axis=1, keepdims=True) + 1e-9)
    d = 1 - np.sum(F[1:] * F[:-1], axis=1)
    d = uniform_filter1d(d, 2)
    marks = []
    for i in range(2, len(d) - 2):
        if d[i] > d[i - 1] and d[i] >= d[i + 1] and d[i] > np.percentile(d, 85):
            t = (i + 1) * block_s
            if not marks or t - marks[-1] > 6.0:
                marks.append(round(t, 1))
    return marks


def main():
    path = sys.argv[1]
    out_json = sys.argv[sys.argv.index('--json') + 1] if '--json' in sys.argv else None
    a, sr = load(path)
    dur = len(a) / sr
    S = stft(a, sr)
    env, fps = onset_env(S, sr)
    pk, score = hits(env, fps)
    times = pk / fps
    lrms, lhop = band_env(a, sr, 30, 120)
    lowt, lowscore = low_hits(lrms, lhop)
    bpm, conf = tempo(env, fps)
    tmap = tempo_map(env, fps)
    sil, thr = silences(*levels(a, sr))
    marks = section_marks(S, sr)
    res = {
        'duration_s': round(dur, 2),
        'hits': int(len(times)),
        'hits_per_min': round(len(times) / (dur / 60), 1),
        'hit_times': [round(float(t), 3) for t in times],
        'median_gap_ms': round(float(np.median(np.diff(times))) * 1000) if len(times) > 1 else None,
        'low_hits': int(len(lowt)),
        'low_hit_times': [round(float(t), 3) for t in lowt],
        'tempo_bpm': round(bpm, 1), 'tempo_conf': round(conf, 2),
        'tempo_map': tmap,
        'tempo_changes': tempo_changes(tmap),
        'sections_s': marks,
        'silences_s': sil,
        'silence_threshold_db': thr,
        'low_env_hop_s': lhop,
        'low_env': [round(float(x / (lrms.max() + 1e-12)), 3) for x in lrms],
    }
    if out_json:
        with open(out_json, 'w') as f:
            json.dump(res, f)
    print(f"dur {dur:.1f}s  hits {len(times)} ({len(times)/(dur/60):.0f}/min)  low hits {len(lowt)}")
    print(f"tempo {bpm:.1f} bpm (conf {conf:.2f})  changes {res['tempo_changes']}")
    print(f"sections {marks}")
    print(f"silences {sil} (threshold {thr} dB)")
    print(f"low hit median gap {np.median(np.diff(lowt))*1000 if len(lowt)>1 else 0:.0f} ms")


if __name__ == '__main__':
    main()
