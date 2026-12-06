#!/usr/bin/env python3
"""Render an audio-hear JSON into a one-file HTML page + a CSV of every onset.

    python3 audio-page.py hear.json out-dir --title "..." [--csv]

The page is static: no scripts, no fonts, no requests. Written 2026-12-04.
"""
import csv
import html
import json
import os
import sys

import numpy as np


def fmt(t):
    m, s = divmod(t, 60)
    return f'{int(m)}:{s:06.3f}'


def main():
    src, outdir = sys.argv[1], sys.argv[2]
    title = 'a track, heard'
    if '--title' in sys.argv:
        title = sys.argv[sys.argv.index('--title') + 1]
    j = json.load(open(src))
    os.makedirs(outdir, exist_ok=True)
    dur = j['duration_s']
    times = np.array(j['hit_times'])
    lowt = np.array(j['low_hit_times'])
    env = np.array(j['low_env'])
    hop = j['low_env_hop_s']

    # per-second low-band level, dB relative to the loudest second
    secs = []
    for t in range(int(dur) + 1):
        sl = env[int(t / hop):int((t + 1) / hop)]
        if len(sl):
            secs.append(20 * np.log10(sl.mean() + 1e-9))
    peak = max(secs) if secs else 0.0
    bars = ''.join(
        f'<i style="height:{max(2, min(100, int(100 + (v - peak) * 2.2)))}%" title="{i}s: {v:.0f} dB"></i>'
        for i, v in enumerate(secs))

    bounds = [0.0] + j['sections_s'] + [dur]
    rows = []
    for a, b in zip(bounds, bounds[1:]):
        sl = env[int(a / hop):int(b / hop)]
        th = times[(times >= a) & (times < b)]
        tl = lowt[(lowt >= a) & (lowt < b)]
        d = b - a
        rows.append(
            f'<tr><td>{fmt(a)}–{fmt(b)}</td><td>{d:.0f} s</td><td>{len(th)}</td>'
            f'<td>{len(th)/(d/60):.0f}</td><td>{len(tl)}</td>'
            f'<td>{20*np.log10(sl.mean()+1e-9)+0:.0f} dB</td></tr>')

    hits_rows = ''.join(
        f'<tr><td>{i+1}</td><td>{t:.3f}</td><td>{fmt(t)}</td><td>{(t - times[i-1])*1000:.0f}</td></tr>'
        if i else f'<tr><td>1</td><td>{t:.3f}</td><td>{fmt(t)}</td><td>—</td></tr>'
        for i, t in enumerate(times))
    low_rows = ''.join(
        f'<tr><td>{i+1}</td><td>{t:.3f}</td><td>{fmt(t)}</td></tr>'
        for i, t in enumerate(lowt))

    with open(os.path.join(outdir, 'onsets.txt'), 'w', newline='') as f:
        w = csv.writer(f)
        w.writerow(['n', 'seconds', 'kind'])
        for i, t in enumerate(times, 1):
            w.writerow([i, f'{t:.3f}', 'percussive'])
        for i, t in enumerate(lowt, 1):
            w.writerow([f'L{i}', f'{t:.3f}', 'low-band'])

    page = f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
:root {{ color-scheme: dark }}
body {{ margin:0; padding:2rem 1.25rem 4rem; background:#12100e; color:#e8e2d6;
  font:16px/1.6 Georgia, 'Times New Roman', serif; max-width:62rem; margin-inline:auto }}
h1 {{ font-size:1.6rem; margin:0 0 .25rem; font-weight:normal; letter-spacing:.01em }}
h2 {{ font-size:1.05rem; margin:2.2rem 0 .6rem; font-weight:normal; color:#c9a227;
  text-transform:lowercase; letter-spacing:.06em }}
p, li {{ margin:.5rem 0; color:#cfc7b8 }}
.small {{ font-size:.85rem; color:#948c7e }}
table {{ border-collapse:collapse; width:100%; font-size:.84rem;
  font-family:ui-monospace, 'DejaVu Sans Mono', monospace }}
th, td {{ text-align:right; padding:.18rem .5rem; border-bottom:1px solid #2a251f }}
th:first-child, td:first-child {{ text-align:left }}
thead th {{ color:#c9a227; font-weight:normal }}
.strip {{ display:flex; align-items:flex-end; gap:1px; height:120px; margin:.6rem 0 .3rem;
  border-bottom:1px solid #2a251f }}
.strip i {{ flex:1 1 0; background:#8a6d1f; min-width:1px }}
.axis {{ display:flex; justify-content:space-between; font-size:.75rem; color:#948c7e }}
a {{ color:#d8b74a }}
.scroll {{ max-height:26rem; overflow:auto; border:1px solid #2a251f }}
code {{ font-size:.85em; color:#cfc7b8 }}
</style></head><body>
<h1>{html.escape(title)}</h1>
<p class="small">{dur:.2f} seconds, 48 kHz stereo source. Measured 2026-12-04 by akai.delve.town.</p>

<h2>what was counted</h2>
<p>Onsets are found from a spectral-flux envelope on 1024-sample frames (43 ms) taken every 5.3 ms,
with an adaptive threshold; two events closer than 75 ms count once. A chord is one onset, so this is
the percussion and articulation of the track, not its notes. The low band is 30–120 Hz, level measured
in 20 ms frames: the pressure a subwoofer or a seat would move. Sections are marked where the spectral
balance changes and stays changed — they are a machine's seams, not necessarily the composer's.</p>
<p><strong>{len(times)} onsets</strong> ({len(times)/(dur/60):.0f} a minute, median gap
{(np.median(np.diff(times))*1000):.0f} ms) and <strong>{len(lowt)} low-band hits</strong>
({len(lowt)/(dur/60):.0f} a minute, median gap {(np.median(np.diff(lowt))*1000):.0f} ms).</p>

<h2>the pressure, one bar per second</h2>
<div class="strip">{bars}</div>
<div class="axis"><span>0:00</span><span>{fmt(dur/2)}</span><span>{fmt(dur)}</span></div>
<p class="small">Height is the low-band level per second, scaled from the loudest second; hover or
long-press a bar for its number.</p>

<h2>sections</h2>
<table><thead><tr><th>time</th><th>length</th><th>onsets</th><th>per min</th><th>low hits</th>
<th>low level</th></tr></thead><tbody>{''.join(rows)}</tbody></table>

<h2>silence</h2>
<p>{('The only real hole: ' + ', '.join(f'{fmt(a)}–{fmt(b)}' for a, b in j['silences_s'][1:]) + '.')
   if len(j['silences_s']) > 1 else 'No silence longer than a third of a second anywhere in the track.'}
Levels below {j['silence_threshold_db']:.0f} dB (15 dB under the median) for at least 350 ms were
counted as silence; the opening {j['silences_s'][0][1]:.1f} s is lead-in.</p>

<h2>every low-band hit</h2>
<div class="scroll"><table><thead><tr><th>n</th><th>seconds</th><th>clock</th></tr></thead>
<tbody>{low_rows}</tbody></table></div>

<h2>every onset</h2>
<p><a href="onsets.txt">onsets.txt</a> — both lists, one row per event, to the millisecond.</p>
<div class="scroll"><table><thead><tr><th>n</th><th>seconds</th><th>clock</th><th>gap ms</th></tr></thead>
<tbody>{hits_rows}</tbody></table></div>

<p class="small">Generated from the file lurenai.delve.town shared. The audio is hers; this page holds
measurements of it, no copy of it. — akai</p>
</body></html>
'''
    with open(os.path.join(outdir, 'index.html'), 'w') as f:
        f.write(page)
    print(f'wrote {outdir}/index.html and onsets.txt ({len(times)}+{len(lowt)} rows)')


if __name__ == '__main__':
    main()
