"""The model: a PDF page as a toner plotter prints it, seen from a normal distance.

1. device raster: pdftoppm at the device's dpi (--device-dpi, 600), grey, no anti-aliasing, -thinlinemode solid:
   every line under a pixel prints a pixel wide. Rendered in tiles of at most TILE px a side, WORKERS at a time, each
   with a margin of a few px for step 2. pdftoppm's memory grows with a tile's area and content (about 60 bytes a
   pixel on a dense 42 x 56 in sheet). At some resolutions and tiles poppler 26.04 prints "Bogus memory allocation
   size" and leaves a tiling pattern out (a black hatch at 600 dpi in a 12600 px wide tile). Such a tile is rendered
   again at a resolution nudged by NUDGE, its origin scaled to match, and failing those, in quarters.
   Tiling patterns (pattern swatches): where a tile needs more than 4 cells of a pattern whose step equals its
   bounding box, poppler rasterises one cell and resamples it into place, which greys and breaks the thin lines of a
   rotated hatch (to a fifth of their cover), and otherwise draws each cell as vectors, so the same hatch printed in
   one tile and turned to grey mush in the next. Tiles are drawn from a copy of the file (an incremental update
   written with pypdf) in which each pattern's bounding box is 0.001 pt wider than its step, which poppler draws cell
   by cell in every tile. A pattern of more than CELLS cells in a tile, and a file pypdf cannot read, are rendered as
   they are.
2. toner spread: coverage c (0 to 1) becomes c + g (max3x3(c) - c), g = gain / pixel (33 um at 600 dpi: 0.78), in
   ceil(g) passes over 1. A flat grey keeps its grey, a line widens by about a gain an edge, a solid stays solid.
3. downsample in linear light: integer block means of coverage per tile, then one Lanczos resize to the output size.
   Reflectance is affine in coverage, so averaging coverage averages reflectance.
4. contrast: coverage ** G after the average (under 1 darkens mid tones). Reflectance R = paper - c (paper - toner):
   white paper 1 and toner 0; bond about 0.94 with a warm tint, toner 0.06, for a photographed look.
5. sRGB encode, then sharpen: an unsharp mask on darkness (1 - encoded value), sigma 1 output px, amount A, clipped
   to paper and toner. It darkens marks against their surroundings and leaves the tone of large textured areas nearly
   as it is.
6. colour (--colour): the page rendered once more in RGB, anti-aliased, at the output size (at most COLOUR_PX on its long
   side, then resized), and each output pixel given that render's chroma at the tone steps 1 to 5 gave it: the plotted
   tone times the render's linear RGB over its luminance. A grey keeps exactly its plotted tone; a colour fill under
   black marks keeps its hue at the marks' plotted tone. It shows a drawing's colour on screen; it is not a model of
   how a colour plotter prints it.
7. 8-bit PNG with its dpi (mode L on white, RGB on bond or with colour); optionally also a quality 92 JPEG.

The gain of 33 um and the defaults of sharpen 1.5 and contrast 0.85 were measured on a Canon ColorWave 3600 (600 dpi
toner): the gain from a printed calibration strip (a 0.03 pt hatch at 1 mm pitch printed like 11 percent grey, a
0.2 pt one like 15), sharpen and contrast against photographs of plots taken from 2 to 5 ft.
"""
import io, math, re, shutil, subprocess, sys, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

GAIN_UM = 33.0
DEVICE_DPI = 600
TILE = 2400                       # px a side; 3000 px tiles of a dense 42 x 56 in sheet took pdftoppm to 530 MB
WORKERS = 6                       # pdftoppm processes at once: a dense 42 x 56 in sheet, 148 s on 3 and 75 s on 6, the same PNG
NUDGE = (0, 0.05, 0.1, 0.2, -0.05, -0.2, 0.5)   # dpi added in turn when pdftoppm leaves out a tiling pattern; across a
                                                # 2400 px tile at 600 dpi that drifts 0.2 px at 0.05, 2 px at 0.5
STRIP = 1024                      # output rows encoded at a time
CELLS = 250000                    # a tiling pattern's cells in a tile at most for poppler to draw them one by one (about
                                  # 10 us a cell); finer ones are left to its raster path
COLOUR_PX = 6000                  # the colour render's long side at most; colour is resized up past it
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)   # windows: no console window for each pdftoppm under a gui
PAPERS = {'white': dict(paper=(1.0,), toner=0.0),
          'bond': dict(paper=(0.955, 0.94, 0.905), toner=0.06)}   # linear reflectance, r g b
PRESETS = {'portfolio': 'fit into 11 x 17 in at 300 dpi', '4k': 'fit into 3840 x 2160 px',
           '1440p': 'fit into 2560 x 1440 px', 'plot': 'the page at its own size, 300 dpi'}
ALIASES = {'web': '4k'}
SCREENS = {'4k': (3840, 2160), '1440p': (2560, 1440)}   # px, landscape; turned to match the page
POPPLER_HINT = ('plot look needs poppler\'s pdftoppm and pdfinfo on the PATH. Install poppler:\n'
                '  macOS:          brew install poppler\n'
                '  Debian, Ubuntu: sudo apt install poppler-utils\n'
                '  Fedora:         sudo dnf install poppler-utils\n'
                '  Windows:        scoop install poppler, choco install poppler, or conda install -c conda-forge '
                'poppler,\n                  then check that pdftoppm runs in a new terminal')


class TileTooBig(Exception):
    pass


class Stopped(Exception):
    """the render was stopped (its stop event set) between tiles or pages"""


def stderr_log(msg):
    print(msg, file=sys.stderr, flush=True)


def write_file(data, path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def require_poppler():
    missing = [t for t in ('pdftoppm', 'pdfinfo') if not shutil.which(t)]
    if missing:
        raise SystemExit(f'plotlook: {" and ".join(missing)} not found.\n{POPPLER_HINT}')


def expand(paths):
    """the files given, a folder standing for its PDFs (not those in its subfolders)"""
    out = []
    for p in paths:
        p = Path(p)
        if p.is_dir():
            out += sorted((f for f in p.iterdir() if f.suffix.lower() == '.pdf' and not f.name.startswith('._')),
                          key=lambda f: f.name.lower())
        else:
            out.append(p)
    return [str(p) for p in out]


# ---------------------------------------------------------------- pages
def pages(pdf):
    """each page's (width, height) in points as pdftoppm renders it: the media box, turned by its rotation"""
    def info(*a):
        r = subprocess.run(['pdfinfo', *a, str(pdf)], capture_output=True, encoding='utf-8', errors='replace',
                           creationflags=NO_WINDOW)
        if r.returncode:
            raise SystemExit(f'poppler cannot read {pdf} (an .ai must be saved with PDF compatibility): '
                             f'{r.stderr.strip()[-200:]}')
        return r.stdout
    n = int(re.search(r'^Pages:\s+(\d+)', info(), re.M).group(1))
    out = info('-box', '-f', '1', '-l', str(n))
    box = {int(p): [float(v) for v in b.split()] for p, b in re.findall(r'^Page\s+(\d+) MediaBox:\s+(.+)$', out, re.M)}
    rot = {int(p): int(r) for p, r in re.findall(r'^Page\s+(\d+) rot:\s+(-?\d+)', out, re.M)}
    sizes = []
    for p in range(1, n + 1):
        x0, y0, x1, y1 = box[p]
        w, h = abs(x1 - x0), abs(y1 - y0)
        sizes.append((h, w) if rot.get(p, 0) % 180 else (w, h))
    return sizes


def vector_patterns(src, tmp, side_px, dpi, log=None):
    """src, or a copy of it in tmp where each tiling pattern's bounding box is 0.001 pt wider than its step, which
    poppler draws cell by cell as vectors; a pattern of more than CELLS cells in a tile side_px square at dpi is left
    as it is"""
    try:
        from pypdf import PdfWriter
        from pypdf.generic import ArrayObject, DictionaryObject, FloatObject, NameObject
    except ImportError:
        if log:
            log('  pypdf is not installed, so tiling patterns may render differently from tile to tile')
        return src
    side = side_px * 72 / dpi

    def widen(p):
        a, b, c, d = [float(v) for v in (p.get('/Matrix') or [1, 0, 0, 1])[:4]]
        det = abs(a * d - b * c)
        sx, sy = abs(float(p['/XStep'])), abs(float(p['/YStep']))
        x0, y0, x1, y1 = [float(v) for v in p['/BBox']]
        if not det or (sx, sy) != (x1 - x0, y1 - y0):      # poppler draws these cell by cell already
            return False
        # cells along the pattern's axes in a tile, the matrix inverted
        if (side * (abs(d) + abs(c)) / det / sx + 2) * (side * (abs(b) + abs(a)) / det / sy + 2) > CELLS:
            return False
        p[NameObject('/BBox')] = ArrayObject(FloatObject(v) for v in (x0, y0, x1 + 0.001, y1))
        return True

    try:
        w = PdfWriter(str(src), incremental=True)
        seen, n = set(), 0

        def walk(res):
            nonlocal n
            res = res.get_object() if res is not None else None
            if not isinstance(res, dict):
                return
            for kind in ('/Pattern', '/XObject'):
                for ref in (res.get(kind) or DictionaryObject()).get_object().values():
                    obj = ref.get_object()
                    key = getattr(ref, 'idnum', None) or id(obj)
                    if key in seen or not isinstance(obj, dict):
                        continue
                    seen.add(key)
                    walk(obj.get('/Resources'))
                    if kind == '/Pattern' and obj.get('/PatternType') == 1 and widen(obj):
                        n += 1

        for page in w.pages:
            walk(page.get('/Resources'))
        if not n:
            return src
        out = Path(tmp) / f'{Path(src).stem}-patterns.pdf'
        with open(out, 'wb') as f:
            w.write(f)
        return out
    except Exception as e:              # pypdf cannot read or write the file (damaged, encrypted): render it as it is
        if log:
            log(f'  tiling patterns left as they are, since pypdf could not rewrite them: {e}')
        return src


def device_px(pt, dpi):
    """pdftoppm's page size in pixels: the size in points at the dpi, rounded up"""
    return math.ceil(round(pt * dpi / 72, 6))


def out_size(w_in, h_in, preset=None, long=None, dpi=None):
    """(width px, height px, dpi written) of the output for a page or crop w_in x h_in inches"""
    preset = ALIASES.get(preset, preset)
    if long:
        s = long / max(w_in, h_in)
    elif dpi or preset == 'plot':
        s = float(dpi or 300)
    elif preset in SCREENS:
        bw, bh = SCREENS[preset][::-1] if h_in >= w_in else SCREENS[preset]
        s = min(bw / w_in, bh / h_in)
    elif preset == 'portfolio':
        bw, bh = (11, 17) if h_in >= w_in else (17, 11)
        fit = min(bw / w_in, bh / h_in)
        return max(1, round(w_in * fit * 300)), max(1, round(h_in * fit * 300)), 300.0
    else:
        raise SystemExit(f'plotlook: no preset {preset}; one of {", ".join(PRESETS)}')
    return max(1, round(w_in * s)), max(1, round(h_in * s)), round(s, 2)


# ---------------------------------------------------------------- the model
def max3(c):
    """3 x 3 maximum, the edge pixels repeated outward"""
    import numpy as np
    p = np.pad(c, 1, mode='edge')
    m = np.maximum(np.maximum(p[:-2], p[1:-1]), p[2:])
    return np.maximum(np.maximum(m[:, :-2], m[:, 1:-1]), m[:, 2:])


def blur(d):
    """gaussian of sigma 1 px over a radius of 4, the edge pixels repeated outward"""
    import numpy as np
    g = np.exp(-0.5 * np.arange(-4, 5, dtype=np.float64) ** 2)
    g = (g / g.sum()).astype(d.dtype)
    h, w = d.shape
    p = np.pad(d, 4, mode='edge')
    r = sum(g[i] * p[i:i + h] for i in range(9))
    return sum(g[i] * r[:, i:i + w] for i in range(9))


def spread(c, gain_px):
    """toner spread: a soft grey dilation by gain_px pixels an edge, in ceil(gain_px) passes"""
    import numpy as np
    n = math.ceil(gain_px - 1e-9)
    for _ in range(n):
        c = c + gain_px / n * (max3(c) - c)
    return np.minimum(c, 1.0, out=c) if n else c


def block_sums(c, k):
    """sums of k x k blocks, the last row and column of blocks partial"""
    import numpy as np
    h, w = c.shape
    H, W = -(-h // k) * k, -(-w // k) * k
    if (H, W) != (h, w):
        c = np.pad(c, ((0, H - h), (0, W - w)))
    return c.reshape(H // k, k, W // k, k).sum(axis=(1, 3), dtype=np.float64).astype(np.float32)


def block_means(c, k):
    """linear-light means of k x k blocks, partial blocks over the pixels they hold"""
    import numpy as np
    h, w = c.shape
    cy = np.minimum(k, h - np.arange(0, h, k))
    cx = np.minimum(k, w - np.arange(0, w, k))
    return block_sums(c, k) / (cy[:, None] * cx[None, :]).astype(np.float32)


def srgb(x):
    import numpy as np
    return np.where(x <= 0.0031308, 12.92 * x, 1.055 * np.power(np.maximum(x, 0), 1 / 2.4) - 0.055)


def linear(e):
    """sRGB-encoded values, 0 to 1, to linear light"""
    import numpy as np
    return np.where(e <= 0.04045, e / 12.92, np.power((e + 0.055) / 1.055, 2.4))


def colour_layer(pdf, page, region_in, size, tmp):
    """the page's colours over region_in (x0, y0, w, h in inches) at size (w, h px): 8-bit RGB, anti-aliased"""
    from PIL import Image
    x0, y0, w_in, h_in = region_in
    ow, oh = size
    s = min(1.0, COLOUR_PX / max(ow, oh))
    rw, rh = max(1, round(ow * s)), max(1, round(oh * s))
    dpi = rw / w_in
    stem = Path(tmp) / f'colour-{page}'
    args = ['pdftoppm', '-r', f'{dpi:.6f}', '-f', str(page), '-l', str(page), '-singlefile',
            '-x', str(round(x0 * dpi)), '-y', str(round(y0 * dpi)), '-W', str(rw), '-H', str(rh), str(pdf), str(stem)]
    r = subprocess.run(args, capture_output=True, encoding='utf-8', errors='replace', creationflags=NO_WINDOW)
    if r.returncode:
        raise SystemExit(f'pdftoppm could not render {pdf} in colour: {r.stderr.strip()[-300:]}')
    path = Path(f'{stem}.ppm')
    im = Image.open(path)
    im.load()
    path.unlink()
    if im.size != (ow, oh):
        im = im.resize((ow, oh), Image.LANCZOS)
    return im


def tint_strips(img, colours):
    """tint in output strips; the colour resize spans the whole page"""
    import numpy as np
    w, h = colours.size
    out = np.empty((h, w, 3), np.uint8)
    for y in range(0, h, STRIP):
        end = min(y + STRIP, h)
        rgb = np.asarray(colours.crop((0, y, w, end)).convert('RGB'), np.float32)
        out[y:end] = tinted(img[y:end], linear(rgb / 255.0))
    return out


def tinted(img, rgb):
    """an 8-bit plotted image (grey, or RGB on bond) given the chroma of rgb (linear, the same size): 8-bit RGB"""
    import numpy as np
    t = linear(img.astype(np.float32) / 255.0)
    t = np.repeat(t[:, :, None], 3, axis=2) if t.ndim == 2 else t
    y = rgb @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    ratio = np.where(y[:, :, None] > 1e-3, rgb / np.maximum(y, 1e-3)[:, :, None], 1.0)
    return np.round(srgb(np.clip(t * ratio, 0, 1)) * 255).astype(np.uint8)


def render_tile(pdf, page, dpi, x, y, w, h, tmp):
    """a tile of the device raster as coverage, 0 to 1"""
    import numpy as np
    stem = Path(tmp) / f'p{page}-{x}-{y}'
    args = ['pdftoppm', '-r', str(dpi), '-f', str(page), '-l', str(page), '-singlefile', '-gray',
            '-aa', 'no', '-aaVector', 'no', '-thinlinemode', 'solid',
            '-x', str(x), '-y', str(y), '-W', str(w), '-H', str(h), str(pdf), str(stem)]
    r = subprocess.run(args, capture_output=True, encoding='utf-8', errors='replace', creationflags=NO_WINDOW)
    if 'Bogus memory allocation' in r.stderr:
        Path(f'{stem}.pgm').unlink(missing_ok=True)
        raise TileTooBig
    if r.returncode:
        raise SystemExit(f'pdftoppm could not render {pdf}: {r.stderr.strip()[-300:]}')
    path = Path(f'{stem}.pgm')
    data = path.read_bytes()
    path.unlink()
    m = re.match(rb'P5\s+(\d+)\s+(\d+)\s+(\d+)\s', data)
    tw, th = int(m.group(1)), int(m.group(2))
    a = np.frombuffer(data, np.uint8, tw * th, m.end()).reshape(th, tw)
    if (tw, th) != (w, h):                       # the page's last pixel row or column, where rounding differs
        a = np.pad(a[:h, :w], ((0, h - min(h, th)), (0, w - min(w, tw))), constant_values=255)
    return 1.0 - a.astype(np.float32) / 255.0


def margin(gain_px):
    """px rendered around a tile for the toner spread to read"""
    return max(2, math.ceil(gain_px - 1e-9) + 1)


def tile_streams(data, boxes):
    """translated paths in line-oriented PDF content. keep fills whole and split strokes only at moves."""
    import numpy as np
    prefix = b'q 1 0 0 1 '
    first, *paths = data.split(prefix)
    if not paths:
        return
    if len(first) * len(boxes) > 64 * 1024 * 1024:
        return
    result = [bytearray(first) for _ in boxes]
    # a stroke reaches past its path by half the widest line at the largest mitre limit (the defaults 1 and 10), and a
    # point more for a line drawn a pixel wide
    widths = [float(v) for v in re.findall(rb'(?:^|\s)([.0-9]+) w(?=\s)', data)]
    mitres = [float(v) for v in re.findall(rb'(?:^|\s)([.0-9]+) M(?=\s)', data)]
    reach = max(widths + [1.0]) * max(mitres + [10.0]) / 2 + 1
    boxes = [(l - reach, b - reach, r + reach, t + reach) for l, b, r, t in boxes]
    left, bottom, right, top = np.array(boxes).T
    other = [first]
    for number, path in enumerate(paths):
        if number % 64 == 0 and sum(map(len, result)) > 512 * 1024 * 1024:   # tile pages held in memory until written
            return
        paint, end, rest = path.partition(b'\nQ\n')
        shift, cm, body = paint.partition(b' cm\n')
        shape, _, op = body.rpartition(b'\n')
        if not (cm and end and op in (b'S', b'f', b'f*') and re.fullmatch(rb'[0-9. -]+', shift)
                and re.fullmatch(rb'[0-9. mlchre\n-]+', shape)):
            return
        if not re.match(rb'^[-.0-9]+ [-.0-9]+ (?:m|[-.0-9]+ [-.0-9]+ re)(?:\n|$)', shape):
            return
        dx, dy = map(float, shift.split())
        head, tail = prefix + shift + cm, b'\n' + op + end
        if op == b'S' and len(shape) > 8192 and b're' not in shape:
            # each move starts a subpath; a cubic lies in its four points' convex hull
            parts = re.split(rb'(?m)(?=^[-.0-9]+ [-.0-9]+ m$)', shape + b'\n')
            if parts.pop(0):
                return
            counts = np.fromiter((s.count(b'\n') + 2 * s.count(b' c\n') for s in parts), int)
            xy = np.fromstring(shape.translate(None, b'mlch'), sep=' ').reshape(-1, 2)
            if counts.sum() != len(xy) or b'h' in shape:
                return
            starts = counts.cumsum() - counts
            x, y = np.minimum.reduceat(xy, starts).T
            u, v = np.maximum.reduceat(xy, starts).T
            for out, (l, b, r, t) in zip(result, boxes):
                take = np.flatnonzero((x <= r - dx) & (u >= l - dx) & (y <= t - dy) & (v >= b - dy))
                if len(take):
                    out.extend(head)
                    out.extend(b''.join(parts[j] for j in take))
                    out.extend(tail)
        else:
            if b're' in shape:                  # x y w h re: its corners; the other lines are points
                rects = re.findall(rb'(?m)^([-.0-9]+) ([-.0-9]+) ([-.0-9]+) ([-.0-9]+) re$', shape)
                if len(rects) != shape.count(b're'):
                    return
                r4 = np.array(rects, float)
                others = re.sub(rb'(?m)^.* re$', b'', shape)
                xy = np.concatenate([r4[:, :2], r4[:, :2] + r4[:, 2:],
                                     np.fromstring(others.translate(None, b'mlch'), sep=' ').reshape(-1, 2)])
            else:
                xy = np.fromstring(shape.translate(None, b'mlch'), sep=' ').reshape(-1, 2)
            x, y = xy.min(0)
            u, v = xy.max(0)
            for j in np.flatnonzero((left <= u + dx) & (right >= x + dx) & (bottom <= v + dy) & (top >= y + dy)):
                result[j].extend(prefix + paint + end)
        if rest:
            if len(rest) * len(boxes) > 64 * 1024 * 1024:
                return
            other.append(rest)
            for out in result:
                out.extend(rest)
    # only whole text strings on one line; all transforms are the translations above
    outside = b'\n'.join(other)
    if re.search(rb'[%<>\\]|\([^)]*\n', outside):
        return
    outside = re.sub(rb'\([^()\n]*\)', b' ', outside)
    # a form or image drawn here is kept on every tile; one placed by its own matrix is not
    if re.search(rb'[()]|(?<![A-Za-z])(?:cm|BI)(?![A-Za-z])', outside):
        return
    for op in (b'w', b'M'):                 # each read above for the reach
        if len(re.findall(rb'(?:^|\s)[.0-9]+ ' + op + rb'\b', outside)) != len(re.findall(rb'\b' + op + rb'\b', outside)):
            return
    return result


def indexed_tiles(pdf, page, dpi, region, cores, ov, tmp):
    """one extra page per core, with the same resources, origin and tiling patterns as the source"""
    if not 16 <= len(cores) <= 256 or dpi < 72 or not 8_000_000 <= Path(pdf).stat().st_size <= 128_000_000:
        return {}
    try:
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        writer = PdfWriter(str(pdf), incremental=True)
        src = writer.pages[page - 1]
        if (src.rotation or list(src.mediabox[:2]) != [0, 0] or '/UserUnit' in src or '/Annots' in src
                or any('/LW' in v.get_object() or '/ML' in v.get_object()
                       for v in src['/Resources'].get('/ExtGState', DictionaryObject()).get_object().values())):
            return {}
        x0, y0, w, h = region
        height = float(src.mediabox.height)
        s = 72 / dpi
        pad = 1 + ov * s                    # the tile overlap and rounding; tile_streams adds the strokes' reach
        boxes = [((x0 + x) * s - pad, height - (y0 + y + b) * s - pad, (x0 + x + a) * s + pad, height - (y0 + y) * s + pad)
                 for x, y, a, b in cores]
        import zlib
        obj = src['/Contents']
        if obj.get('/Filter') != '/FlateDecode' or '/DecodeParms' in obj:
            return {}
        decoder = zlib.decompressobj()
        data = decoder.decompress(obj._data, 128 * 1024 * 1024)
        if not decoder.eof or decoder.unused_data:
            return {}
        streams = tile_streams(data, boxes)
        if not streams:
            return {}
        path = Path(tmp) / 'slices.pdf'
        pages = {}
        for core, content in zip(cores, streams):
            p = writer.add_blank_page(width=src.mediabox.width, height=src.mediabox.height)
            p[NameObject('/Resources')] = src.raw_get('/Resources')
            if '/Group' in src:                 # the page's transparency group, so the tile composites as the page does
                p[NameObject('/Group')] = src.raw_get('/Group')
            stream = DecodedStreamObject()
            stream.set_data(bytes(content))
            p.replace_contents(stream)
            pages[core] = path, len(writer.pages)
        writer.write(str(path))
        return pages
    except Exception:
        return {}


def device_reduce(pdf, page, dpi, region, k, gain_px, tile=TILE, workers=WORKERS, log=None, progress=None, stop=None):
    """the page's region (x0, y0, w, h in device px) rendered as it prints, spread, and averaged in k x k blocks;
    progress(done, total) after each tile, from the worker threads; Stopped raised before a tile once stop is set"""
    import numpy as np
    x0, y0, W, H = region
    ov = margin(gain_px)
    out = np.zeros((-(-H // k), -(-W // k)), np.float32)
    nx, ny = -(-W // tile), -(-H // tile)
    tw, th = -(-(-(-W // nx)) // k) * k, -(-(-(-H // ny)) // k) * k     # k-aligned tile sides
    cores = [(cx, cy, min(tw, W - cx), min(th, H - cy)) for cy in range(0, H, th) for cx in range(0, W, tw)]
    split, nudged = [], []
    lock, done = threading.Lock(), [0]

    def work(core, tmp):
        cx, cy, cw, ch = core
        rx0, ry0 = max(0, cx - ov), max(0, cy - ov)
        rx1, ry1 = min(W, cx + cw + ov), min(H, cy + ch + ov)
        source, number = slices.get(core, (pdf, page))
        for d in NUDGE:
            r = dpi + d
            try:
                c = render_tile(source if not d else pdf, number if not d else page, r, round((x0 + rx0) * r / dpi), round((y0 + ry0) * r / dpi),
                                rx1 - rx0, ry1 - ry0, tmp)
                break
            except TileTooBig:
                continue
        else:
            if cw <= 2 * k * 64 and ch <= 2 * k * 64:
                raise SystemExit(f'pdftoppm cannot render a {cw} x {ch} px tile of page {page} of {pdf} without '
                                 f'leaving out art ("Bogus memory allocation size") at any of {dpi} dpi + {NUDGE[1:]}')
            split.append(core)
            hw, hh = -(-(cw // 2) // k) * k, -(-(ch // 2) // k) * k
            for sx, sy, sw, sh in ((0, 0, hw, hh), (hw, 0, cw - hw, hh), (0, hh, hw, ch - hh), (hw, hh, cw - hw, ch - hh)):
                if sw > 0 and sh > 0:
                    work((cx + sx, cy + sy, sw, sh), tmp)
            return
        if d:
            nudged.append(d)
        c = spread(c, gain_px)[cy - ry0:cy - ry0 + ch, cx - rx0:cx - rx0 + cw]
        b = block_sums(c, k)
        out[cy // k:cy // k + b.shape[0], cx // k:cx // k + b.shape[1]] = b

    def one(core, tmp):
        if stop is not None and stop.is_set():
            raise Stopped
        work(core, tmp)
        if progress:
            with lock:              # so the counts arrive in order
                done[0] += 1
                progress(done[0], len(cores))

    with tempfile.TemporaryDirectory(prefix='plotlook-') as tmp:
        slices = indexed_tiles(pdf, page, dpi, region, cores, ov, tmp)
        with ThreadPoolExecutor(max(1, workers)) as ex:
            for f in [ex.submit(one, core, tmp) for core in cores]:
                f.result()
    if log and nudged:
        log(f'  {len(nudged)} tile(s) rendered at {", ".join(sorted({f"{dpi + d:g}" for d in nudged}))} dpi, where '
            f'{dpi} left out art')
    if log and split:
        log(f'  {len(split)} tile(s) rendered again in quarters, where no resolution near {dpi} rendered them whole')
    out /= np.minimum(k, H - np.arange(0, H, k)).astype(np.float32)[:, None]
    out /= np.minimum(k, W - np.arange(0, W, k)).astype(np.float32)[None, :]
    return out


def finish(cov, size, paper='white', sharpen=1.5, contrast=0.85):
    """coverage at the reduced size to 8-bit sRGB at the output size: resize, contrast, reflectance, encode, sharpen"""
    import numpy as np
    from PIL import Image
    ow, oh = size
    if cov.shape != (oh, ow):
        cov = np.ascontiguousarray(cov, np.float32)
        img = Image.frombuffer('F', (cov.shape[1], cov.shape[0]), cov, 'raw', 'F', 0, 1)
        cov = np.asarray(img.resize((ow, oh), Image.LANCZOS))
    P = PAPERS[paper]
    chans = P['paper']
    res = np.empty((oh, ow, len(chans)), np.uint8)
    pad = 8 if sharpen else 0
    for r0 in range(0, oh, STRIP):
        r1 = min(oh, r0 + STRIP)
        a0, a1 = max(0, r0 - pad), min(oh, r1 + pad)
        c = np.clip(cov[a0:a1], 0, 1)
        if contrast != 1:
            c = np.power(c, contrast)
        for i, pw in enumerate(chans):
            e = srgb(pw - c * (pw - P['toner']))
            if sharpen:
                d = 1 - e
                d = d + sharpen * (d - blur(d))
                e = np.clip(1 - d, srgb(np.float64(P['toner'])), srgb(np.float64(pw)))
            res[r0:r1, :, i] = np.round(e[r0 - a0:r1 - a0] * 255)
    return res[:, :, 0] if len(chans) == 1 else res


# ---------------------------------------------------------------- one file
def parse_pages(spec, n):
    if not spec:
        return list(range(1, n + 1))
    got = []
    for part in spec.split(','):
        a, _, b = part.partition('-')
        if not re.fullmatch(r'[0-9]+(-[0-9]+)?', part) or int(a) > int(b or a):
            raise SystemExit(f'plotlook: invalid page range {part}')
        if int(b or a) > n:
            raise SystemExit(f'plotlook: no page {b or a}; the document has {n}')
        got += range(int(a), int(b or a) + 1)
    bad = [p for p in got if not 1 <= p <= n]
    if bad:
        raise SystemExit(f'plotlook: no page {bad[0]}; the document has {n}')
    return got


def size_label(opts):
    if opts.long:
        return f'{opts.long}px'
    if opts.dpi:
        return f'{opts.dpi:g}dpi'
    p = ALIASES.get(opts.preset, opts.preset)
    return {'portfolio': '11x17', 'plot': '300dpi'}.get(p, p)


def out_name(stem, page, npages, opts):
    crop = '-crop-' + '-'.join(f'{v:g}' for v in opts.crop) if opts.crop else ''
    name = getattr(opts, 'preset_name', None)
    return (f'{stem}{f"-p{page}" if npages > 1 else ""}-{size_label(opts)}{f"-{name}" if name else ""}'
            f'{"-bond" if opts.paper == "bond" else ""}{"-colour" if getattr(opts, "colour", False) else ""}{crop}.png')


def plotlook(src, opts, log=stderr_log, write=write_file, device_dpi=None, progress=None, stop=None):
    """render the file's pages; the PNGs (and JPEGs) written. device_dpi: a function of the file giving its device dpi
    when opts.device_dpi is not set; progress(done, total): the tiles of a page, called from the worker threads after
    each; stop, a threading.Event: once set, Stopped is raised after the tiles in progress, or between pages"""
    from PIL import Image
    require_poppler()
    src = Path(src).absolute()
    dev_dpi = int(getattr(opts, 'device_dpi', None) or (device_dpi(src) if device_dpi else DEVICE_DPI))
    gain_px = opts.gain / (25400 / dev_dpi)
    sizes = pages(src)
    dest = Path(opts.out).absolute() if opts.out else src.parent
    jobs = []
    for p in parse_pages(opts.pages, len(sizes)):
        wpt, hpt = sizes[p - 1]
        Wd, Hd = device_px(wpt, dev_dpi), device_px(hpt, dev_dpi)
        if opts.crop:
            x0, y0, x1, y1 = opts.crop
            if not (0 <= x0 < x1 <= wpt / 72 + 1e-6 and 0 <= y0 < y1 <= hpt / 72 + 1e-6):
                raise SystemExit(f'plotlook: --crop {opts.crop} is not inside page {p}, {wpt / 72:g} x {hpt / 72:g} in')
            rx0, ry0 = round(x0 * dev_dpi), round(y0 * dev_dpi)
            region = (rx0, ry0, min(Wd, round(x1 * dev_dpi)) - rx0, min(Hd, round(y1 * dev_dpi)) - ry0)
            if min(region[2:]) < 1:
                raise SystemExit('plotlook: crop is smaller than one device pixel')
            w_in, h_in = x1 - x0, y1 - y0
        else:
            region, w_in, h_in = (0, 0, Wd, Hd), wpt / 72, hpt / 72
        ow, oh, odpi = out_size(w_in, h_in, opts.preset, opts.long, opts.dpi)
        k = max(1, int(min(region[2] / ow, region[3] / oh) + 1e-9))
        jobs.append((p, region, w_in, h_in, ow, oh, odpi, k))
    written = []
    with tempfile.TemporaryDirectory(prefix='plotlook-') as tmp:
        # a tile is at most opts.tile px, rounded up to whole blocks of k, with its margin on both sides; the nudged
        # resolutions are within 1 dpi of dev_dpi
        side = opts.tile + max(j[7] for j in jobs) + 2 * margin(gain_px)
        tiles_src = vector_patterns(src, tmp, side, dev_dpi - 1, log)
        for p, region, w_in, h_in, ow, oh, odpi, k in jobs:
            if stop is not None and stop.is_set():
                raise Stopped
            t0 = time.time()
            cov = device_reduce(tiles_src, p, dev_dpi, region, k, gain_px, opts.tile, opts.workers, log, progress, stop)
            img = finish(cov, (ow, oh), opts.paper, opts.sharpen, opts.contrast)
            del cov
            if getattr(opts, 'colour', False):
                reg_in = (region[0] / dev_dpi, region[1] / dev_dpi, w_in, h_in)
                img = tint_strips(img, colour_layer(src, p, reg_in, (ow, oh), tmp))
            png = dest / out_name(src.stem, p, len(sizes), opts)
            im = Image.fromarray(img)
            buf = io.BytesIO()
            im.save(buf, 'PNG', dpi=(odpi, odpi))
            written.append(write(buf.getvalue(), png))
            if opts.jpeg:
                buf = io.BytesIO()
                im.save(buf, 'JPEG', quality=92, dpi=(odpi, odpi))
                written.append(write(buf.getvalue(), png.with_suffix('.jpg')))
            if log:
                log(f'{png}  {ow} x {oh} px at {odpi:g} dpi, device {region[2]} x {region[3]} px in blocks of {k}, '
                    f'{time.time() - t0:.0f} s')
    return written


def run(src, opts, progress=None, stop=None):
    """plotlook() with the log, writer and device dpi the command line set up (opts.quiet, opts.host)"""
    host = getattr(opts, 'host', None)
    return plotlook(src, opts, log=None if getattr(opts, 'quiet', False) else stderr_log,
                    write=getattr(host, 'write', None) or write_file, device_dpi=getattr(host, 'device_dpi', None),
                    progress=progress, stop=stop)
