"""
svg_events.py - reads your face-timeline SVG charts (Inkscape) into an events table.

For every face it recovers, per row (A1, B3, C2 ...), the intervals where the row shows
smoke / fire / faint-sporadic, plus the first/second impact times. The time axis is calibrated from
the chart's own tick labels, and rows are matched to the label column by position.
Standard library only. Cached next to each SVG as <name>.events.json.
"""
import re, json, os, collections, glob
import xml.etree.ElementTree as ET
SVGNS='{http://www.w3.org/2000/svg}'
def mat_mul(a,b):  # a*b ; matrices as (a,b,c,d,e,f)
    return (a[0]*b[0]+a[2]*b[1], a[1]*b[0]+a[3]*b[1], a[0]*b[2]+a[2]*b[3], a[1]*b[2]+a[3]*b[3],
            a[0]*b[4]+a[2]*b[5]+a[4], a[1]*b[4]+a[3]*b[5]+a[5])
def parse_tr(s):
    m=(1,0,0,1,0,0)
    for name,args in re.findall(r'(\w+)\(([^)]*)\)', s or ''):
        v=[float(x) for x in re.split(r'[ ,]+',args.strip()) if x]
        if name=='translate': t=(1,0,0,1,v[0],v[1] if len(v)>1 else 0)
        elif name=='scale': t=(v[0],0,0,v[1] if len(v)>1 else v[0],0,0)
        elif name=='matrix': t=tuple(v)
        else: t=(1,0,0,1,0,0)
        m=mat_mul(m,t)
    return m
def apply(m,x,y): return (m[0]*x+m[2]*y+m[4], m[1]*x+m[3]*y+m[5])
def path_subpaths(d):
    """split a path into subpaths, returning the list of point lists"""
    toks=re.findall(r'[A-Za-z]|-?\d*\.?\d+(?:[eE][-+]?\d+)?', d)
    # find indices where a new M/m starts (after the first)
    idx=[i for i,t in enumerate(toks) if t in ('M','m')]
    if len(idx)<=1: return [path_points(d)]
    # recompute with absolute tracking: walk the whole path once, cutting at each M/m
    pts_all=[]; cur=[]
    i=0; cx=cy=sx=sy=0; cmd=None
    def num():
        nonlocal i; v=float(toks[i]); i+=1; return v
    while i<len(toks):
        if re.match(r'[A-Za-z]',toks[i]): cmd=toks[i]; i+=1
        if cmd in 'zZ': cx,cy=sx,sy; continue
        rel=cmd.islower(); c=cmd.upper()
        if c in 'ML':
            x,y=num(),num()
            if rel: x+=cx;y+=cy
            cx,cy=x,y
            if c=='M':
                if cur: pts_all.append(cur)
                cur=[]; sx,sy=cx,cy; cmd='l' if rel else 'L'
            cur.append((cx,cy))
        elif c=='H':
            x=num(); cx=x+cx if rel else x; cur.append((cx,cy))
        elif c=='V':
            y=num(); cy=y+cy if rel else y; cur.append((cx,cy))
        elif c=='C':
            for _ in range(3):
                x,y=num(),num()
                if rel: x+=cx;y+=cy
                cur.append((x,y)); last=(x,y)
            cx,cy=last
        elif c in 'SQ':
            for _ in range(2):
                x,y=num(),num()
                if rel: x+=cx;y+=cy
                cur.append((x,y)); last=(x,y)
            cx,cy=last
        elif c=='A':
            r1,r2,rot,fa,fs,x,y=[num() for _ in range(7)]
            if rel: x+=cx;y+=cy
            cx,cy=x,y; cur.append((cx,cy))
        else: break
    if cur: pts_all.append(cur)
    return pts_all
def path_points(d):
    toks=re.findall(r'[A-Za-z]|-?\d*\.?\d+(?:[eE][-+]?\d+)?', d)
    pts=[]; i=0; cx=cy=sx=sy=0; cmd=None
    def num():
        nonlocal i; v=float(toks[i]); i+=1; return v
    while i<len(toks):
        if re.match(r'[A-Za-z]',toks[i]): cmd=toks[i]; i+=1
        if cmd in 'zZ': cx,cy=sx,sy; continue
        rel=cmd.islower(); c=cmd.upper()
        if c=='M' or c=='L' or c=='T':
            x,y=num(),num(); 
            if rel: x+=cx;y+=cy
            cx,cy=x,y; pts.append((cx,cy))
            if c=='M': sx,sy=cx,cy; cmd='l' if rel else 'L'
        elif c=='H':
            x=num(); cx=x+cx if rel else x; pts.append((cx,cy))
        elif c=='V':
            y=num(); cy=y+cy if rel else y; pts.append((cx,cy))
        elif c=='C':
            for _ in range(3):
                x,y=num(),num()
                if rel: x+=cx;y+=cy
                pts.append((x,y)); last=(x,y)
            cx,cy=last
        elif c in 'SQ':
            for _ in range(2):
                x,y=num(),num()
                if rel: x+=cx;y+=cy
                pts.append((x,y)); last=(x,y)
            cx,cy=last
        elif c=='A':
            r1,r2,rot,fa,fs,x,y=[num() for _ in range(7)]
            if rel: x+=cx;y+=cy
            cx,cy=x,y; pts.append((cx,cy))
        else: break
    return pts
def style_of(e):
    st={}
    for k in ('fill','stroke','stroke-dasharray','stroke-width','fill-opacity','opacity'):
        if e.get(k): st[k]=e.get(k)
    for part in (e.get('style') or '').split(';'):
        if ':' in part: k,v=part.split(':',1); st[k.strip()]=v.strip()
    return st
def load(path):
    root=ET.parse(path).getroot(); out=[]
    def walk(e,m):
        for c in e:
            t=c.tag.replace(SVGNS,'')
            cm=mat_mul(m,parse_tr(c.get('transform')))
            if t=='g': walk(c,cm)
            elif t=='path' and c.get('d'):
                for sub_i,sub in enumerate(path_subpaths(c.get('d'))):
                    pts=[apply(cm,x,y) for x,y in sub]
                    if pts:
                        xs=[p[0] for p in pts]; ys=[p[1] for p in pts]
                        out.append(dict(kind='path',id=c.get('id'),sub=sub_i,bbox=(min(xs),min(ys),max(xs),max(ys)),style=style_of(c),n=len(pts)))
            elif t=='circle':
                cx,cy,r=float(c.get('cx')),float(c.get('cy')),float(c.get('r'))
                x,y=apply(cm,cx,cy); out.append(dict(kind='circle',id=c.get('id'),bbox=(x-r,y-r,x+r,y+r),style=style_of(c)))
            elif t=='text':
                txt=''.join(c.itertext()).strip()
                x,y=float(c.get('x') or 0),float(c.get('y') or 0)
                # tspans may carry own x/y
                ts=c.find(SVGNS+'tspan')
                if ts is not None and ts.get('x'): x,y=float(ts.get('x')),float(ts.get('y') or y)
                x,y=apply(cm,x,y); out.append(dict(kind='text',text=txt,x=x,y=y,style=style_of(c)))
            elif t=='image':
                x,y,w,h=[float(c.get(k) or 0) for k in ('x','y','width','height')]
                x0,y0=apply(cm,x,y); x1,y1=apply(cm,x+w,y+h)
                out.append(dict(kind='image',id=c.get('id'),bbox=(x0,y0,x1,y1)))
    walk(root,(1,0,0,1,0,0)); return out


def strip_images(text):
    return re.sub(r'(data:image/[a-z]+;base64,)[A-Za-z0-9+/=\s]+', r'\1', text)

def classify(st):
    f, sk, da = st.get('fill'), st.get('stroke'), st.get('stroke-dasharray')
    f = f.lower() if f else f; sk = sk.lower() if sk else sk
    if f == '#cccccc' and sk == '#959595': return 'smoke'
    if f in ('#ec872c', '#dc6136'): return 'fire'
    if f in (None, 'none') and sk == '#959595' and da and da.startswith('3'): return 'faint'
    if f in (None, 'none') and sk == '#dc6136' and da and da.startswith('3'): return 'faint'   # dashed orange = faint fire
    return None

def merge(segs, gap=0.6):
    segs = sorted(segs); out = []
    for a, b in segs:
        if out and a <= out[-1][1] + gap: out[-1][1] = max(out[-1][1], b)
        else: out.append([a, b])
    return out

def extract(path):
    face = re.search(r'wtc\d-(\w+?)-face', os.path.basename(path)).group(1)
    tmp = path + '.stripped.tmp'
    with open(path, encoding='utf-8') as f: txt = strip_images(f.read())
    vbm = re.search(r'viewBox="([\d.\s-]+)"', txt)
    vb = [float(v) for v in vbm.group(1).split()][2:] if vbm else [302.4, 41.1]
    with open(tmp, 'w', encoding='utf-8') as f: f.write(txt)
    try: els = load(tmp)
    finally: os.remove(tmp)
    texts = [e for e in els if e['kind'] == 'text']
    ticks = [(int(m[1])*3600+int(m[2])*60+int(m[3]), e['x'], e['y']) for e in texts
             for m in [re.fullmatch(r'(\d{1,2}):(\d{2}):(\d{2})', e['text'])] if m and not e['text'].startswith('0')]
    ymode = collections.Counter(round(y) for _, _, y in ticks).most_common(1)[0][0]
    ticks = sorted((t, x) for t, x, y in ticks if round(y) == ymode)
    n = len(ticks); mt = sum(t for t, _ in ticks)/n; mx = sum(x for _, x in ticks)/n
    b = sum((t-mt)*(x-mx) for t, x in ticks) / sum((t-mt)**2 for t, _ in ticks); a = mx - b*mt
    resid = max(abs(x-(a+b*t)) for t, x in ticks)
    toT = lambda x: (x-a)/b
    labs = [(e['text'], e['x'], e['y']) for e in texts if re.fullmatch(r'[A-Z]\d', e['text'])]
    colx = collections.Counter(round(x) for _, x, _ in labs).most_common(1)[0][0]
    rows = sorted([(t, y) for t, x, y in labs if round(x) == colx], key=lambda r: r[1])
    ax0, ax1 = a + b*ticks[0][0] - 2, a + b*ticks[-1][0] + 2
    ytop, ybot = rows[0][1] - 3, rows[-1][1] + 3
    bars = []; nodata = []
    for e in els:
        if e['kind'] != 'path': continue
        x0, y0, x1, y1 = e['bbox']
        st = e['style']
        if (st.get('fill', '').lower() == '#ff0000' and st.get('fill-opacity') == '0.25' and x1 > ax0 and x0 < ax1 and y1 > ytop and y0 < ybot):
            nodata.append((toT(max(x0, ax0)), toT(min(x1, ax1)), y0, y1))   # translucent red box = no data for the rows it covers
        k = classify(st)
        if not k: continue
        yc = (y0+y1)/2
        if x1 < ax0 or x0 > ax1 or yc < ytop or yc > ybot or (y1-y0) > 2.6 or (x1-x0) < 0.05: continue
        bars.append((k, x0, x1, yc))
    best = None
    for d10 in range(-25, 26):
        d = d10/10; err = sum(min(abs(yc-(ly+d)) for _, ly in rows) for k, x0, x1, yc in bars)
        if best is None or err < best[0]: best = (err, d)
    off = best[1]
    per = collections.defaultdict(lambda: collections.defaultdict(list))
    for k, x0, x1, yc in bars:
        lab = min(rows, key=lambda r: abs(yc-(r[1]+off)))
        per[lab[0]][k].append((toT(x0), toT(x1)))
    nd = {}
    for r, ly in rows:
        rc = ly + off
        nd[r] = [[round(p, 1), round(q, 1)] for p, q in merge([(p, q) for p, q, y0, y1 in nodata if y0 - 0.25 <= rc <= y1 + 0.25], 1.0)]
    events = {}
    for r, _ in rows:
        segs = []
        for k, lst in per[r].items():
            big = [s for s in lst if s[1]-s[0] > 1.6]
            small = [s for s in lst if s[1]-s[0] <= 1.6 and not any(B[0]-0.8 <= s[0] and s[1] <= B[1]+0.8 for B in big)]
            for a0, a1 in merge(big + small):
                segs.append(dict(state=k, t0=round(a0, 1), t1=round(a1, 1)))
        events[r] = sorted(segs, key=lambda s: (s['t0'], s['state']))
    imp = {}
    for e in texts:
        m = re.fullmatch(r'(First|Second) Impact(\d\d):(\d\d):(\d\d)', e['text'])
        if m: imp[m[1].lower()] = int(m[2])*3600 + int(m[3])*60 + int(m[4])
    return dict(face=face, source=os.path.basename(path), rows=[r for r, _ in rows], events=events,
                nodata=nd, impacts=imp, viewbox=vb,
                axis=dict(sec_per_mm=1/b, tick_residual_mm=round(resid, 3), row_offset=off))

def _load_from_svgs(folder):
    """{face: data} for every *-<face>-face_*.svg in folder; cached beside each svg."""
    out = {}
    for p in sorted(glob.glob(os.path.join(folder, '*-face*.svg'))):
        if 'template' in os.path.basename(p).lower(): continue
        cache = p + '.events.json'
        try:
            if os.path.exists(cache) and os.path.getmtime(cache) >= os.path.getmtime(p):
                d = json.load(open(cache, encoding='utf-8'))
            else:
                d = extract(p); json.dump(d, open(cache, 'w', encoding='utf-8'))
            out[d['face']] = d
        except Exception as e:
            print('WARNING: could not read', p, '-', e)
    for p in sorted(glob.glob(os.path.join(folder, '*.events.json'))):      # faces converted from PNG (png_events.py)
        if p.endswith('.svg.events.json'): continue
        try:
            d = json.load(open(p, encoding='utf-8'))
            d.setdefault('axis', {}).setdefault('tick_residual_mm', 0)
            out.setdefault(d['face'], d)
        except Exception as e:
            print('WARNING: could not read', p, '-', e)
    for f, d in out.items(): d.setdefault('ignore', []); d.setdefault('moments', []); d.setdefault('merges', {}); d.setdefault('nodata', {})
    apply_edits(out, folder)
    _registry_load(folder)
    return out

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

def _cut(evs, a, b, new_state=None):
    """Remove (new_state None) or re-state the part of every event inside [a, b]; parts outside keep their state."""
    out = []
    for e in evs:
        if e['t1'] <= a or e['t0'] >= b: out.append(e); continue
        if e['t0'] < a: out.append(dict(e, t1=a))
        if e['t1'] > b: out.append(dict(e, t0=b))
        if new_state: out.append(dict(e, t0=max(e['t0'], a), t1=min(e['t1'], b), state=new_state))
    return sorted(out, key=lambda e: (e['t0'], e['t1']))

def apply_edits(out, folder):
    """events/edits.csv - one line per change, easy to edit in Excel/Sheets (see the README).
    columns: face, action, row, start, end, value, note
      add      row, start, end, value=smoke|fire   draw a smoke/fire stretch (blank end = to the end of the chart, blank start = from the start)
      set      row, start, end, value=smoke|fire   whatever is already drawn inside that range becomes smoke/fire
      remove   row, start, end                     erase whatever is drawn in that range
      nodata   row (blank = every row), start, end the face could not be seen
      ignore   row                                  keep the row on the chart but out of every state
      moments  row                                  the row marks single moments, not durations (drawn as diamonds, ignored in states)
      merge    row=state id, value=state id         the first state is just a continuation of the second (the second prevails)"""
    fp = os.path.join(folder, 'edits.csv')
    if not os.path.exists(fp): return
    import csv
    with open(fp, encoding='utf-8-sig', newline='') as fh:
        lines = [r for r in csv.reader(fh) if r and not (r[0].strip().startswith('#')) and any(c.strip() for c in r)]
    if not lines: return
    hdr = [h.strip().lower() for h in lines[0]]
    for n, r in enumerate(lines[1:], 2):
        g = dict(zip(hdr, [c.strip() for c in r + [''] * len(hdr)]))
        try:
            f, act, row = g.get('face', '').lower(), g.get('action', '').lower(), g.get('row', '')
            if f not in out: raise ValueError(f'unknown face "{f}"')
            d = out[f]; a = parse_t(g.get('start'), T_START); b = parse_t(g.get('end'), T_END); val = g.get('value', '').lower()
            if act == 'merge': d['merges'][int(row)] = int(val); continue
            rows = [row] if row else list(d['rows'])
            for rr in rows:
                if rr not in d['rows']: raise ValueError(f'unknown row "{rr}" on {f}')
                if act == 'add':
                    if val not in ('smoke', 'fire'): raise ValueError('value must be smoke or fire')
                    d['events'].setdefault(rr, []).append(dict(state=val, t0=a, t1=b))
                elif act == 'set':
                    if val not in ('smoke', 'fire'): raise ValueError('value must be smoke or fire')
                    d['events'][rr] = _cut(d['events'].get(rr, []), a, b, val)
                elif act == 'remove': d['events'][rr] = _cut(d['events'].get(rr, []), a, b)
                elif act == 'nodata': d['nodata'].setdefault(rr, []).append([a, b])
                elif act == 'ignore': d['ignore'].append(rr)
                elif act == 'moments': d['moments'].append(rr)
                else: raise ValueError(f'unknown action "{act}"')
        except Exception as e:
            print(f'WARNING: edits.csv line {n} skipped - {e}')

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
    """The charts: events/charts.csv (+ events/settings.csv) if present - the files you edit by hand - otherwise read from the SVG charts."""
    if os.path.exists(os.path.join(folder, 'charts.csv')):
        out = _load_from_csv(folder)
        _registry_load(folder)
        return out
    return _load_from_svgs(folder)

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

def export_csv(folder):
    """Write charts.csv and settings.csv from whatever load_faces reads now (charts.csv/settings.csv, or the SVG charts as a fallback), as a starting point to edit by hand."""
    import csv
    faces = _load_from_svgs(folder)
    tc = lambda t: f"{int(round(t) // 3600):02d}:{int(round(t) % 3600 // 60):02d}:{int(round(t) % 60):02d}"
    with open(os.path.join(folder, 'charts.csv'), 'w', newline='', encoding='utf-8') as fh:
        w = csv.writer(fh)
        fh.write('# Chart data - see EDITING_CHARTS.md. kind is row / smoke / fire / nodata / moment. Times are HH:MM:SS.\n')
        w.writerow(['face', 'row', 'kind', 'start', 'end', 'note'])
        for f in ('north', 'east', 'south', 'west'):
            d = faces.get(f)
            if not d: continue
            for r in sorted(d['rows'], key=_natkey):
                w.writerow([f, r, 'row', '', '', ''])
                mom = r in d['moments']
                for e in sorted((e for e in d['events'].get(r, []) if e['state'] in ('smoke', 'fire')), key=lambda e: e['t0']):
                    if mom: w.writerow([f, r, 'moment', tc((e['t0'] + e['t1']) / 2), '', ''])
                    elif round(e['t1']) > round(e['t0']): w.writerow([f, r, e['state'], tc(e['t0']), tc(e['t1']), ''])
                for a, b in sorted(d['nodata'].get(r, [])):
                    if round(b) > round(a): w.writerow([f, r, 'nodata', tc(a), tc(b), ''])
    with open(os.path.join(folder, 'settings.csv'), 'w', newline='', encoding='utf-8') as fh:
        w = csv.writer(fh)
        fh.write('# Settings - see EDITING_CHARTS.md. setting is ignore / merge / impact / min_state_seconds.\n')
        w.writerow(['face', 'setting', 'a', 'b', 'note'])
        w.writerow(['all', 'min_state_seconds', '10', '', ''])
        for f in ('north', 'east', 'south', 'west'):
            d = faces.get(f)
            if not d: continue
            for k, v in (d.get('impacts') or {}).items(): w.writerow([f, 'impact', k, tc(v), ''])
            for r in d['ignore']: w.writerow([f, 'ignore', r, '', ''])
            for k, v in sorted(d['merges'].items()): w.writerow([f, 'merge', k, v, ''])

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
    if '--export-csv' in sys.argv:
        export_csv(sys.argv[1]); print('wrote charts.csv and settings.csv in', sys.argv[1]); raise SystemExit
    if '--states' in sys.argv:                       # python svg_events.py events --states   -> events/<face>_states.csv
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
        print(f, 'rows', d['rows'], 'impacts', d['impacts'], 'no-data rows', {r: v for r, v in d['nodata'].items() if v}, 'axis resid mm', d['axis']['tick_residual_mm'])
