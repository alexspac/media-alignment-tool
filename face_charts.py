"""
face_charts.py - loads the face-timeline charts and builds the state tables used by the Time block.

Charts are edited by hand in two spreadsheets-style files in the events folder:
  charts.csv    one line per row of a face diagram (kind "row") and per smoke / fire / nodata / moment bar
  settings.csv  ignored rows, merged states, impact times, minimum state length
state_ids.json remembers which id each distinct state was given, so example photo names stay valid when charts change.
The four *-face-template*.svg files are the clickable face diagrams (see load_templates).
See events/EDITING_CHARTS.md.

    python face_charts.py events --check    list what was read and flag anything odd
    python face_charts.py events --states   write events/<face>_states.csv for each face
Standard library only.
"""
import re, json, os, glob


T_START, T_END = 31560, 32580                       # the charts run 08:46:00 - 09:03:00

def parse_t(x, default=None):
    """'08:51:08' (HH:MM:SS), '8:51' (HH:MM) or plain seconds since midnight -> seconds since midnight."""
    x = (x or '').strip()
    if not x: return default
    pm = re.search(r'\s*([AaPp])\.?[Mm]\.?$', x)
    if pm: x = x[:pm.start()].strip()
    try:
        if ':' in x:
            p = [float(v) for v in x.split(':')]
            if len(p) == 2: p.append(0)
            if len(p) != 3: raise ValueError
            t = p[0] * 3600 + p[1] * 60 + p[2]
        else: t = float(x)
        if pm and pm.group(1).lower() == 'p' and t < 12 * 3600: t += 12 * 3600
    except ValueError:
        raise ValueError(f'bad time "{x}" (write HH:MM:SS, e.g. 08:51:08)')
    if not (8 * 3600 <= t <= 10 * 3600): raise ValueError(f'time "{x}" is outside 08:00-10:00 - check it (write HH:MM:SS)')
    return t

_REG = {'path': None, 'data': {}}
def _registry_load(folder):
    """events/state_ids.json remembers which id each distinct face state was given (and where each window was), so example
    photo names stay valid when charts are edited: a state whose rows change keeps the id of the old state it replaces."""
    _REG['path'] = os.path.join(folder, 'state_ids.json')
    try: data = json.load(open(_REG['path'], encoding='utf-8')) if os.path.exists(_REG['path']) else {}
    except Exception: data = {}
    for f, v in list(data.items()):                  # older flat format: {key: id}
        if 'keys' not in v: data[f] = {'keys': v, 'windows': []}
    _REG['data'] = data
def _registry_assign(face, segs, rows):
    """segs: [{a, b, tup}] -> {tup: id}; also remembers the windows for next time."""
    R = _REG['data'].setdefault(face, {'keys': {}, 'windows': []}); keys, old = R['keys'], R['windows']
    key = lambda tup: '|'.join(f'{r}={v}' for r, v in zip(rows, tup))
    cur = {}
    for sg in segs: cur.setdefault(key(sg['tup']), []).append(sg)
    used = {keys[k] for k in cur if k in keys}
    pairs = {}                                         # new key -> {old id: overlap}  (only old states that no longer exist as they were)
    for k, sgs in cur.items():
        if k in keys: continue
        for a, b, oid, ok in old:
            if ok in cur or oid in used: continue
            ov = sum(max(0, min(sg['b'], b) - max(sg['a'], a)) for sg in sgs)
            if ov > 0: pairs.setdefault(k, {})[oid] = pairs.get(k, {}).get(oid, 0) + ov
    flat = sorted(((ov, k, oid) for k, d in pairs.items() for oid, ov in d.items()), reverse=True)
    for ov, k, oid in flat:
        if k in keys or oid in used: continue
        for ok in [ok for ok, i in keys.items() if i == oid and ok not in cur]: del keys[ok]
        keys[k] = oid; used.add(oid)
    nxt = max(list(keys.values()) + [i for _, _, i, _ in old], default=0)
    ids = {}
    for sg in segs:
        k = key(sg['tup'])
        if k not in keys: nxt += 1; keys[k] = nxt
        ids[sg['tup']] = keys[k]
    R['windows'] = [[sg['a'], sg['b'], ids[sg['tup']], key(sg['tup'])] for sg in segs]
    try: json.dump(_REG['data'], open(_REG['path'], 'w', encoding='utf-8'))
    except Exception: pass
    return ids

def _natkey(r): 
    m = re.match(r'([A-Za-z]+)(\d+)', r); return (m.group(1), int(m.group(2))) if m else (r, 0)


def load_faces(folder):
    """The charts: events/charts.csv (+ events/settings.csv) -> {face: data}."""
    if not os.path.exists(os.path.join(folder, 'charts.csv')):
        raise SystemExit(f'\nNo charts found: {os.path.join(folder, "charts.csv")} does not exist (see events/EDITING_CHARTS.md).')
    out = _load_from_csv(folder)
    _registry_load(folder)
    return out

def _load_from_csv(folder):
    import csv
    def rows_of(name):
        fp = os.path.join(folder, name)
        if not os.path.exists(fp): return []
        with open(fp, encoding='utf-8-sig', newline='') as fh:
            rs = [r for r in csv.reader(fh) if r and not r[0].strip().startswith('#') and any(c.strip() for c in r)]
        return rs
    out = {}
    def face(f):
        return out.setdefault(f, dict(face=f, source='charts.csv', rows=[], events={}, nodata={}, impacts={}, ignore=[], moments=[], merges={}, axis={'tick_residual_mm': 0}))
    cs = rows_of('charts.csv')
    if cs:
        hdr = [h.strip().lower() for h in cs[0]]
        for n, r in enumerate(cs[1:], 2):
            g = dict(zip(hdr, [c.strip() for c in r + [''] * len(hdr)]))
            try:
                f, row, kind = g['face'].lower(), g['row'], g['kind'].lower()
                if f not in ('north', 'east', 'south', 'west'): raise ValueError(f'unknown face "{f}"')
                if not re.fullmatch(r'[A-Za-z]+\d+', row): raise ValueError(f'bad row name "{row}"')
                d = face(f)
                if row not in d['rows']: d['rows'].append(row)
                d['events'].setdefault(row, []); d['nodata'].setdefault(row, [])
                if kind == 'row': continue
                a = parse_t(g.get('start')); b = parse_t(g.get('end'), a)
                if a is None: raise ValueError('start time missing')
                if b < a: raise ValueError('end is before start')
                if kind in ('smoke', 'fire'): d['events'][row].append(dict(state=kind, t0=a, t1=b))
                elif kind == 'nodata': d['nodata'][row].append([a, b])
                elif kind == 'moment':
                    d['events'][row].append(dict(state='smoke', t0=a, t1=b))
                    if row not in d['moments']: d['moments'].append(row)
                else: raise ValueError(f'unknown kind "{kind}" (use row, smoke, fire, nodata or moment)')
            except Exception as e:
                print(f'WARNING: charts.csv line {n} skipped - {e}')
    for d in out.values(): d['rows'].sort(key=_natkey)
    ss = rows_of('settings.csv')
    if ss:
        hdr = [h.strip().lower() for h in ss[0]]
        for n, r in enumerate(ss[1:], 2):
            g = dict(zip(hdr, [c.strip() for c in r + [''] * len(hdr)]))
            try:
                f, st = g['face'].lower(), g['setting'].lower()
                if st == 'min_state_seconds':
                    for d in out.values(): d['min_len'] = float(g['a']);
                    continue
                if f not in out: raise ValueError(f'unknown face "{f}"')
                d = out[f]
                if st == 'ignore': d['ignore'].append(g['a'])
                elif st == 'merge': d['merges'][int(g['a'])] = int(g['b'])
                elif st == 'impact': d['impacts'][g['a'].lower()] = parse_t(g['b'])
                else: raise ValueError(f'unknown setting "{st}"')
            except Exception as e:
                print(f'WARNING: settings.csv line {n} skipped - {e}')
    for d in out.values():                       # a row of single moments can't define a lasting state
        for r in d['moments']:
            if r not in d['ignore']: d['ignore'].append(r)
    return out

RANK = {'smoke': 2, 'fire': 3}                      # "faint" is deliberately ignored: it counts as clear
NAMES = ['none', 'none', 'smoke', 'fire']

def face_states(d, rows=None, t0=31560, t1=32580, min_len=None):
    """Every distinct whole-face state, in time order. Faint is ignored.
    Returns {rows, windows:[{id,t0,t1,state:{row:'none|smoke|fire|nodata'}}]}; ids are numbered by first appearance,
    so a state that comes back later keeps its id (one example image per id)."""
    if min_len is None: min_len = d.get('min_len', 10)
    rows = [r for r in (rows or d['rows']) if r not in (d.get('ignore') or [])]
    ev, nd = d['events'], d.get('nodata', {})
    cuts = {t0, t1}
    for r in rows:
        for e in ev.get(r, []):
            if e['state'] in RANK:
                cuts |= {max(t0, min(t1, e['t0'])), max(t0, min(t1, e['t1']))}
        for a, b in nd.get(r, []):
            cuts |= {max(t0, min(t1, a)), max(t0, min(t1, b))}
    cuts = sorted(cuts)
    def st(r, t):
        for a, b in nd.get(r, []):
            if a <= t < b: return 'nodata'
        k = 0
        for e in ev.get(r, []):
            if e['state'] in RANK and e['t0'] <= t < e['t1']: k = max(k, RANK[e['state']])
        return NAMES[k]
    segs = []
    for a, b in zip(cuts, cuts[1:]):
        if b - a < 0.25: continue
        tup = tuple(st(r, (a + b) / 2) for r in rows)
        if segs and segs[-1][2] == tup: segs[-1][1] = b
        else: segs.append([a, b, tup])
    segs = [dict(a=a, b=b, tup=tup, ab=[]) for a, b, tup in segs]
    # states shorter than min_len are rolled into whichever neighbour they most resemble (fewest rows different);
    # the rolled-in stretch is remembered so the UI can warn how it differs
    def dist(x, y): return sum(1 for p, q in zip(x, y) if p != q)
    while len(segs) > 1:
        i = min(range(len(segs)), key=lambda k: segs[k]['b'] - segs[k]['a'])
        sg = segs[i]
        if sg['b'] - sg['a'] >= min_len: break
        nb = [k for k in (i - 1, i + 1) if 0 <= k < len(segs)]
        k = min(nb, key=lambda k: (dist(sg['tup'], segs[k]['tup']), -(segs[k]['b'] - segs[k]['a'])))
        h = segs[k]; h['a'] = min(h['a'], sg['a']); h['b'] = max(h['b'], sg['b'])
        h['ab'] += [(sg['a'], sg['b'], sg['tup'])] + sg['ab']
        del segs[i]
        j = max(0, min(i, k) - 0)
        m = 0
        while m < len(segs) - 1:                       # join neighbours that are now identical
            if segs[m]['tup'] == segs[m + 1]['tup']:
                segs[m]['b'] = segs[m + 1]['b']; segs[m]['ab'] += segs[m + 1]['ab']; del segs[m + 1]
            else: m += 1
    use_reg = bool(_REG['path'] and min_len > 0)
    ids = _registry_assign(d.get('face', '?'), segs, rows) if use_reg else {}
    out = []
    for sg in segs:
        tup = sg['tup']
        if tup not in ids: ids[tup] = len(ids) + 1
        ab = []
        for a, b, t in sg['ab']:
            diff = {r: v for r, v, w in zip(rows, t, tup) if v != w}
            if diff: ab.append(dict(t0=a, t1=b, diff=diff))
        out.append(dict(id=ids[tup], t0=sg['a'], t1=sg['b'], state=dict(zip(rows, tup)), absorbed=sorted(ab, key=lambda x: x['t0'])))
    mg = d.get('merges') or {}                      # states the operator declared to be a continuation of another state
    if mg:
        byid = {w['id']: w for w in out}
        for k, v in mg.items():
            if k not in byid or v not in byid: print(f"WARNING: {d.get('face')}: merge {k} -> {v} ignored (state {k if k not in byid else v} does not exist now)")
        for i, w in enumerate(out):
            h = mg.get(w['id'])
            if h and h in byid:
                diff = {r: v for r, v in w['state'].items() if v != byid[h]['state'][r]}
                if diff: w['absorbed'] = sorted(w['absorbed'] + [dict(t0=w['t0'], t1=w['t1'], diff=diff)], key=lambda x: x['t0'])
                w['id'] = h; w['state'] = dict(byid[h]['state'])
        j = 0
        while j < len(out) - 1:
            if out[j]['id'] == out[j + 1]['id']:
                out[j]['t1'] = out[j + 1]['t1']; out[j]['absorbed'] += out[j + 1]['absorbed']; del out[j + 1]
            else: j += 1
    return dict(rows=rows, windows=out, n_states=len({w['id'] for w in out}))

def load_templates(folder):
    """{face: svg text} for *-face-template*.svg. Every shape labelled B3 etc. in Inkscape gets data-row="B3"."""
    out = {}
    for p in sorted(glob.glob(os.path.join(folder, '*face-template*.svg'))):
        m = re.search(r'(north|east|south|west)', os.path.basename(p), re.I)
        if not m: continue
        txt = open(p, encoding='utf-8').read()
        txt = re.sub(r'<(\w+)\b((?:[^>"]|"[^"]*")*?)inkscape:label="([A-Z]\d+)"', lambda mm: f'<{mm.group(1)}{mm.group(2)}data-row="{mm.group(3)}" inkscape:label="{mm.group(3)}"', txt)
        txt = re.sub(r'<\?xml[^>]*\?>|<!--.*?-->', '', txt, flags=re.S)
        txt = re.sub(r'<sodipodi:namedview.*?/>', '', txt, flags=re.S)
        out[m.group(1).lower()] = txt
    return out

def check(folder):
    faces = load_faces(folder)
    tc = lambda t: f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{int(t % 60):02d}"
    for f, d in faces.items():
        bars = sum(len(v) for v in d['events'].values()); nd = sum(len(v) for v in d['nodata'].values())
        fs = face_states(d)
        print(f"{f}: {len(d['rows'])} rows, {bars} smoke/fire bars, {nd} no-data spans, ignored {d['ignore'] or '-'}, moments {d['moments'] or '-'}  ->  {len(fs['windows'])} windows, {fs['n_states']} states")
        for r, evs in d['events'].items():
            for e in evs:
                if e['t0'] < T_START - 60 or e['t1'] > T_END + 60: print(f'   note: {f} {r} has a bar outside the chart range ({tc(e["t0"])} - {tc(e["t1"])})')
            ss = sorted((e for e in evs if d['moments'].count(r) == 0), key=lambda e: e['t0'])
            for x, y in zip(ss, ss[1:]):
                if x['state'] == y['state'] and y['t0'] < x['t1']: print(f'   note: {f} {r} has two overlapping {x["state"]} bars ({tc(x["t0"])} - {tc(x["t1"])} and {tc(y["t0"])} - {tc(y["t1"])}); harmless, but you may want to join them')

if __name__ == '__main__':
    import sys, csv
    if '--check' in sys.argv:
        check(sys.argv[1]); raise SystemExit
    if '--states' in sys.argv:                       # python face_charts.py events --states   -> events/<face>_states.csv
        folder = sys.argv[1]
        for f, d in load_faces(folder).items():
            fs = face_states(d)
            tc = lambda t: f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{int(t % 60):02d}"
            with open(os.path.join(folder, f + '_states.csv'), 'w', newline='') as fh:
                w = csv.writer(fh); w.writerow(['window #', 'from', 'to', 'seconds'] + fs['rows'] + ['state id', 'short states rolled in'])
                for i, x in enumerate(fs['windows'], 1):
                    w.writerow([i, tc(x['t0']), tc(x['t1']), round(x['t1'] - x['t0'])] + [x['state'][r] for r in fs['rows']] + [x['id'], '; '.join(f"{tc(q['t0'])}-{tc(q['t1'])} ({', '.join(r + '=' + v for r, v in q['diff'].items())})" for q in x['absorbed'])])
            print(f, len(fs['windows']), 'windows,', fs['n_states'], 'distinct states')
        raise SystemExit
    for f, d in load_faces(sys.argv[1] if len(sys.argv) > 1 else 'events').items():
        print(f, 'rows', d['rows'], 'impacts', d['impacts'], 'no-data rows', {r: v for r, v in d['nodata'].items() if v})
