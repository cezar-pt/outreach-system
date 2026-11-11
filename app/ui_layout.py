"""Lay out a generated UI tree (data, never code) into the allowlisted SVG subset of app.raster.

A model proposes the composition from a small set of primitives (boxes in rows, columns and grids,
text, buttons, inputs, tables, badges, ...). This module validates every field, measures text with
the metrics of the installed Arial files (a conservative estimate otherwise), wraps it, and reports
layout problems (overflow, clipped lines, tiny text, low contrast, missing glyphs) instead of hiding
them. Output uses only rect/text/title with literal colours, plus at most one "media" slot per view that
holds an embedded PNG (a generated picture already re-encoded by the isolated raster worker) or, without
one, a plain panel; the existing raster worker renders it offline with no scripts, links or network access.
"""
import html
from pathlib import Path
import re
import struct

import base64

from app.raster import IMAGE_PREFIX, MAX_SOURCE_BYTES, validate_svg

VERSION = 1
HEX = re.compile(r'#[0-9a-fA-F]{6}')
CAPTION = 'Proposed concept \u00b7 illustrative demo data'
FONT = 'Arial, sans-serif'
# Views: canvas width, minimum text size, minimum control height, maximum canvas height (docs/MOCKUP_GUIDELINES.md).
VIEWS = {'desktop': {'width': 688, 'min_text': 12, 'min_control': 32, 'max_height': 2600},
         'mobile': {'width': 300, 'min_text': 12, 'min_control': 44, 'max_height': 2400}}
MAX_NODES = 450
MAX_DEPTH = 14
MAX_ELEMENTS = 950  # validate_svg accepts at most 1000 nodes including the root and title
FONT_DIRS = (Path(r'C:\Windows\Fonts'), Path('/usr/share/fonts/truetype/msttcorefonts'),
             Path('/Library/Fonts'), Path('/System/Library/Fonts/Supplemental'))


# ---------------------------------------------------------------- font metrics
class Metrics:
    """Advance widths from a TrueType file's cmap (format 4) and hmtx tables; read-only, bounded."""

    def __init__(self, path):
        data = Path(path).read_bytes()[:20_000_000]
        tables = {}
        for i in range(min(struct.unpack('>H', data[4:6])[0], 64)):
            tag, _, offset, length = struct.unpack('>4sIII', data[12 + 16 * i:28 + 16 * i])
            tables[tag] = data[offset:offset + length]
        self.units = struct.unpack('>H', tables[b'head'][18:20])[0]
        count = struct.unpack('>H', tables[b'hhea'][34:36])[0]
        hmtx = tables[b'hmtx']
        self.advances = [struct.unpack('>H', hmtx[4 * i:4 * i + 2])[0] for i in range(count)]
        self.cmap = self._cmap(tables[b'cmap'])
        self.name = Path(path).name

    @staticmethod
    def _cmap(table):
        for i in range(struct.unpack('>H', table[2:4])[0]):
            platform, encoding, offset = struct.unpack('>HHI', table[4 + 8 * i:12 + 8 * i])
            if (platform, encoding) == (3, 1) and struct.unpack('>H', table[offset:offset + 2])[0] == 4:
                sub = table[offset:]
                segments = struct.unpack('>H', sub[6:8])[0] // 2
                ends = struct.unpack(f'>{segments}H', sub[14:14 + 2 * segments])
                base = 16 + 2 * segments
                starts = struct.unpack(f'>{segments}H', sub[base:base + 2 * segments])
                deltas = struct.unpack(f'>{segments}h', sub[base + 2 * segments:base + 4 * segments])
                ranges_at = base + 4 * segments
                ranges = struct.unpack(f'>{segments}H', sub[ranges_at:ranges_at + 2 * segments])
                mapping = {}
                for s, (start, end, delta, rng) in enumerate(zip(starts, ends, deltas, ranges)):
                    if start == 0xFFFF:
                        continue
                    for code in range(start, min(end, 0x2FFF) + 1):
                        if rng == 0:
                            glyph = (code + delta) & 0xFFFF
                        else:
                            at = ranges_at + 2 * s + rng + 2 * (code - start)
                            glyph = struct.unpack('>H', sub[at:at + 2])[0]
                            glyph = (glyph + delta) & 0xFFFF if glyph else 0
                        if glyph:
                            mapping[code] = glyph
                return mapping
        raise ValueError('font has no Unicode BMP cmap')

    def has(self, char):
        return ord(char) in self.cmap

    def width(self, text, size):
        last = self.advances[-1]
        return sum(self.advances[g] if (g := self.cmap.get(ord(c), 0)) < len(self.advances) else last
                   for c in text) * size / self.units


class Estimate:
    """Conservative fallback when Arial is not installed (as app.concepts draws its template)."""
    name = 'conservative-estimate'

    def has(self, char):
        return 32 <= ord(char) < 0x2FFF

    def width(self, text, size):
        return sum(0.3 if c in " ilI.,:;'!|" else 0.95 if c in 'MWmw@%' else 1.2 if ord(c) > 127 else 0.64
                   for c in text) * size


_METRICS = {}


def metrics(bold):
    key = 'bold' if bold else 'regular'
    if key not in _METRICS:
        found = Estimate()
        for folder in FONT_DIRS:
            path = folder / ('arialbd.ttf' if bold else 'arial.ttf')
            if path.is_file():
                try:
                    found = Metrics(path)
                    break
                except (ValueError, struct.error, KeyError, OSError):
                    continue
        _METRICS[key] = found
    return _METRICS[key]


def text_width(text, size, weight=400):
    return metrics(weight >= 600).width(text, size)


# ---------------------------------------------------------------- schema
COMMON = {'type', 'id', 'width', 'grow'}
FIELDS = {
    'box': {'direction', 'columns', 'gap', 'padding', 'align', 'justify', 'fill', 'radius', 'border', 'border_width',
            'min_height', 'children'},
    'text': {'text', 'size', 'weight', 'color', 'align', 'max_lines', 'line_height', 'provenance'},
    'button': {'label', 'variant', 'fill', 'color', 'size', 'height'},
    'input': {'label', 'value', 'placeholder', 'fill', 'border', 'color', 'label_color', 'size', 'height', 'trailing'},
    'badge': {'text', 'fill', 'color', 'size'},
    'divider': {'color', 'thickness'},
    'table': {'columns', 'rows', 'size', 'color', 'header_fill', 'header_color', 'stripe', 'border', 'row_padding'},
    'progress': {'value', 'fill', 'track', 'height'},
    'avatar': {'initials', 'fill', 'color', 'size'},
    'checkbox': {'label', 'checked', 'accent', 'color', 'size'},
    'toggle': {'label', 'on', 'accent', 'color', 'size'},
    'spacer': {'height'},
    'media': {'asset', 'height', 'fill'},
}
ENUMS = {'direction': ('row', 'column', 'grid'), 'align': ('start', 'center', 'end', 'stretch'),
         'justify': ('start', 'center', 'end', 'between'), 'variant': ('primary', 'secondary', 'ghost'),
         'provenance': ('observed', 'proposed', 'demo')}
NUMBERS = {'gap': (0, 64), 'radius': (0, 40), 'border_width': (1, 4), 'min_height': (0, 2000), 'size': (10, 48),
           'max_lines': (1, 12), 'line_height': (1.1, 1.8), 'height': (4, 200), 'thickness': (1, 4),
           'value': (0, 1), 'grow': (0, 12), 'row_padding': (4, 20), 'columns': (2, 4)}
STRINGS = {'text': 400, 'label': 120, 'value': 160, 'placeholder': 120, 'initials': 2, 'trailing': 24, 'id': 40}
COLOURS = {'fill', 'color', 'border', 'header_fill', 'header_color', 'stripe', 'track', 'accent', 'label_color'}


class DesignError(ValueError):
    def __init__(self, problems):
        super().__init__('; '.join(problems[:12]))
        self.problems = problems


def _check_text(value, maximum, where, problems):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        problems.append(f'{where}: text must be 1-{maximum} characters')
    elif any(ord(c) < 32 or 0x7F <= ord(c) < 0xA0 or 0xD800 <= ord(c) < 0xE000 for c in value):
        problems.append(f'{where}: control characters are not allowed')


def validate_tree(node, where='root', depth=0, counter=None, problems=None):
    """Strict field validation of a generated UI tree; every problem is reported with its path."""
    counter = counter if counter is not None else [0]
    problems = problems if problems is not None else []
    counter[0] += 1
    if counter[0] > MAX_NODES:
        if counter[0] == MAX_NODES + 1:
            problems.append(f'{where}: more than {MAX_NODES} nodes in one view; simplify')
        return problems
    if depth > MAX_DEPTH:
        problems.append(f'{where}: nested deeper than {MAX_DEPTH} levels')
        return problems
    if not isinstance(node, dict) or node.get('type') not in FIELDS:
        problems.append(f'{where}: each node is an object whose type is one of {", ".join(FIELDS)}')
        return problems
    kind = node['type']
    unknown = set(node) - COMMON - FIELDS[kind]
    if unknown:
        problems.append(f'{where} ({kind}): unsupported field(s) {", ".join(sorted(unknown))}')
    width = node.get('width')
    if width is not None and width not in ('fill', 'hug') and not (type(width) in (int, float) and 8 <= width <= 1200):
        problems.append(f'{where}: width is "fill", "hug" or a number of pixels from 8 to 1200')
    for key, value in node.items():
        if key in ENUMS and value not in ENUMS[key]:
            problems.append(f'{where}.{key}: one of {", ".join(ENUMS[key])}')
        elif key in COLOURS and not (isinstance(value, str) and HEX.fullmatch(value)):
            problems.append(f'{where}.{key}: a literal colour like #1a2b3c')
        elif key == 'height' and kind == 'media':
            continue  # checked below (80-280)
        elif key in NUMBERS and key not in {'value', 'columns'} or key == 'value' and kind == 'progress' \
                or key == 'columns' and kind == 'box':
            low, high = NUMBERS[key]
            if type(value) not in (int, float) or isinstance(value, bool) or not low <= value <= high:
                problems.append(f'{where}.{key}: a number from {low} to {high}')
        elif key == 'asset':
            continue  # checked below
        elif key in STRINGS and key != 'id' and not (key == 'value' and kind == 'progress'):
            _check_text(value, STRINGS[key], f'{where}.{key}', problems)
        elif key == 'id' and not (isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,40}', value)):
            problems.append(f'{where}.id: letters, digits, dashes')
    if kind == 'text' and 'text' not in node or kind in {'button', 'checkbox', 'toggle'} and 'label' not in node:
        problems.append(f'{where} ({kind}): missing its text')
    if kind == 'badge' and 'text' not in node or kind == 'avatar' and 'initials' not in node:
        problems.append(f'{where} ({kind}): missing its text')
    if kind == 'input' and not ({'value', 'placeholder'} & set(node)):
        problems.append(f'{where} (input): give a value or a placeholder')
    if kind == 'media':
        counter.append('media')
        if node.get('asset') != 'hero':
            problems.append(f'{where}.asset: "hero" (the one generated picture of this design)')
        if type(node.get('height', 160)) not in (int, float) or not 80 <= node.get('height', 160) <= 280:
            problems.append(f'{where}.height: a number from 80 to 280')
        if counter.count('media') > 1:
            problems.append(f'{where}: at most one media node per view')
    if kind == 'text' and node.get('weight', 400) not in (400, 700):
        problems.append(f'{where}.weight: 400 or 700')
    for key in ('checked', 'on'):
        if key in node and type(node[key]) is not bool:
            problems.append(f'{where}.{key}: true or false')
    if 'padding' in node:
        padding = node['padding']
        values = padding if isinstance(padding, list) else [padding]
        if len(values) not in (1, 2, 4) or not all(type(v) in (int, float) and 0 <= v <= 96 for v in values):
            problems.append(f'{where}.padding: a number, [vertical, horizontal] or [top, right, bottom, left], 0-96')
    if kind == 'table':
        columns, rows = node.get('columns'), node.get('rows')
        if not isinstance(columns, list) or not 1 <= len(columns) <= 6:
            problems.append(f'{where}.columns: 1-6 columns')
        else:
            for i, column in enumerate(columns):
                if not isinstance(column, dict) or set(column) - {'label', 'weight', 'align'} or 'label' not in column:
                    problems.append(f'{where}.columns[{i}]: {{"label", "weight", "align"}}')
                    continue
                _check_text(column['label'], 40, f'{where}.columns[{i}].label', problems)
                if column.get('weight', 1) not in range(1, 7):
                    problems.append(f'{where}.columns[{i}].weight: 1-6')
                if column.get('align', 'left') not in ('left', 'right', 'center'):
                    problems.append(f'{where}.columns[{i}].align: left, right or center')
        if not isinstance(rows, list) or not 1 <= len(rows) <= 20:
            problems.append(f'{where}.rows: 1-20 rows')
        elif isinstance(columns, list):
            for r, row in enumerate(rows):
                if not isinstance(row, list) or len(row) != len(columns):
                    problems.append(f'{where}.rows[{r}]: one cell per column')
                    continue
                for c, cell in enumerate(row):
                    _check_text(cell, 120, f'{where}.rows[{r}][{c}]', problems)
    if kind == 'box':
        children = node.get('children', [])
        if not isinstance(children, list) or len(children) > 40:
            problems.append(f'{where}.children: a list of at most 40 nodes')
        else:
            for i, child in enumerate(children):
                validate_tree(child, f'{where}.children[{i}]', depth + 1, counter, problems)
    elif 'children' in node:
        problems.append(f'{where}: only boxes have children')
    return problems


# ---------------------------------------------------------------- colour
def _luminance(colour):
    channels = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast(first, second):
    a, b = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (a + 0.05) / (b + 0.05)


def readable_on(background, preferred=('#5f6b7a', '#9aa5b1', '#ffffff', '#1f2933')):
    return next((c for c in preferred if contrast(c, background) >= 4.5), '#000000' if _luminance(background) > .2 else '#ffffff')


# ---------------------------------------------------------------- layout
def wrap(text, size, weight, width):
    """Greedy word wrap; returns (lines, broke_a_word)."""
    lines, current, broke = [], '', False
    for word in text.split():
        candidate = f'{current} {word}' if current else word
        if text_width(candidate, size, weight) <= width:
            current = candidate
            continue
        if current:
            lines.append(current)
        current = ''
        if text_width(word, size, weight) > width:
            broke = True
            for char in word:
                if current and text_width(current + char, size, weight) > width:
                    lines.append(current)
                    current = ''
                current += char
        else:
            current = word
    return lines + ([current] if current else []), broke


def _padding(node):
    value = node.get('padding', 0)
    values = value if isinstance(value, list) else [value]
    if len(values) == 1:
        return values * 4
    if len(values) == 2:
        return [values[0], values[1], values[0], values[1]]
    return list(values)


class Layout:
    def __init__(self, view, palette_text='#1f2933'):
        self.view = VIEWS[view]
        self.name = view
        self.problems, self.warnings, self.texts, self.media = [], [], [], []
        self.default_text = palette_text

    def problem(self, where, message):
        self.problems.append(f'{self.name} {where}: {message}')

    # -- intrinsic (max-content) widths, used for "hug"
    def intrinsic(self, node):
        kind = node['type']
        if kind == 'text':
            return text_width(node['text'], node.get('size', 15), node.get('weight', 400))
        if kind == 'button':
            size = node.get('size', 15)
            return text_width(node['label'], size, 700) + 2 * max(16, size)
        if kind == 'badge':
            size = node.get('size', 12)
            return text_width(node['text'], size, 700) + size + 8
        if kind == 'avatar':
            return node.get('size', 36)
        if kind in {'checkbox', 'toggle'}:
            size = node.get('size', 14)
            return (40 if kind == 'toggle' else 26) + text_width(node['label'], size)
        if kind == 'input':
            return 200
        if kind == 'box':
            pad = _padding(node)
            children = node.get('children', [])
            gap = node.get('gap', 0)
            inner = [self.width_of(c, None) for c in children]
            if node.get('direction', 'column') == 'row':
                content = sum(inner) + gap * max(0, len(children) - 1)
            elif node.get('direction') == 'grid':
                columns = node.get('columns', 2)
                content = max(inner or [0]) * columns + gap * (columns - 1)
            else:
                content = max(inner or [0])
            return content + pad[1] + pad[3] + 2 * (node.get('border_width', 1) if 'border' in node else 0)
        return 120

    def width_of(self, node, available):
        width = node.get('width')
        if type(width) in (int, float):
            return width
        natural = self.intrinsic(node)
        return natural if available is None else min(natural, available)

    # -- placement: every layout call returns (height, ops) with ops relative to the node's top-left
    def place(self, node, width, background, where, force_height=None):
        kind = node['type']
        method = getattr(self, '_' + kind)
        if kind == 'box':
            return method(node, width, background, where, force_height)
        return method(node, width, background, where)

    def _text_lines(self, value, size, weight, width, max_lines, where):
        lines, broke = wrap(value, size, weight, width)
        if broke:
            self.problem(where, f'a word in "{value[:40]}" is wider than its {width:.0f}px space')
        if len(lines) > max_lines:
            self.problem(where, f'"{value[:40]}" needs {len(lines)} lines but max_lines is {max_lines}; '
                                'give it more width, shorten it or raise max_lines')
        return lines

    def _emit_text(self, ops, x, y, value, size, weight, colour, background, where, span=None, role='text'):
        measured = text_width(value, size, weight)
        if size < self.view['min_text'] and role != 'badge' or size < 11:
            self.problem(where, f'text "{value[:30]}" is {size}px; the minimum is {self.view["min_text"]}px')
        required = 3.0 if size >= 18 or size >= 14 and weight >= 700 else 4.5
        ratio = contrast(colour, background)
        if ratio < required:
            self.problem(where, f'text "{value[:30]}" has contrast {ratio:.1f}:1 on {background} (needs {required}:1)')
        missing = sorted({c for c in value if not metrics(weight >= 600).has(c)})
        if missing:
            self.problem(where, f'unsupported character(s) {" ".join(repr(c) for c in missing)} in "{value[:30]}"')
        self.texts.append({'text': value, 'size': size, 'where': where, 'role': role})
        ops.append(('text', x, y, value, size, weight, colour, span or measured))

    def _text(self, node, width, background, where):
        size = node.get('size', 15)
        weight = node.get('weight', 400)
        line = round(size * node.get('line_height', 1.35))
        lines = self._text_lines(node['text'], size, weight, width, node.get('max_lines', 6), where)
        ops = []
        for i, value in enumerate(lines):
            measured = text_width(value, size, weight)
            offset = {'center': (width - measured) / 2, 'right': width - measured}.get(node.get('align'), 0)
            self._emit_text(ops, max(0, offset), i * line + (line - size) / 2 + size * 0.82, value, size, weight,
                            node.get('color', self.default_text), background, where,
                            role=node.get('provenance', 'proposed'))
        return len(lines) * line, ops

    def _button(self, node, width, background, where):
        size = node.get('size', 15)
        height = node.get('height', max(self.view['min_control'], 40))
        variant = node.get('variant', 'primary')
        fill = node.get('fill', '#1f3b57' if variant == 'primary' else background)
        colour = node.get('color', '#ffffff' if variant == 'primary' else '#1f3b57')
        if height < self.view['min_control']:
            self.problem(where, f'button "{node["label"][:30]}" is {height}px tall; the minimum is {self.view["min_control"]}px')
        ops = []
        if variant == 'secondary':
            ops.append(('rect', 0, 0, width, height, colour, 8))
            ops.append(('rect', 1.5, 1.5, width - 3, height - 3, fill, 6.5))
        elif variant == 'primary':
            ops.append(('rect', 0, 0, width, height, fill, 8))
        surface = fill if variant != 'ghost' else background
        lines = self._text_lines(node['label'], size, 700, width - 24, 1, where)
        measured = text_width(lines[0], size, 700) if lines else 0
        if lines:
            self._emit_text(ops, (width - measured) / 2, height / 2 + size * 0.35, lines[0], size, 700, colour,
                            surface, where, role='control')
        return height, ops

    def _input(self, node, width, background, where):
        size = node.get('size', 15)
        height = node.get('height', max(self.view['min_control'], 40))
        ops, y = [], 0
        if height < self.view['min_control']:
            self.problem(where, f'input is {height}px tall; the minimum is {self.view["min_control"]}px')
        if node.get('label'):
            label_size = max(12, size - 2)
            lines = self._text_lines(node['label'], label_size, 700, width, 2, where)
            for value in lines:
                self._emit_text(ops, 0, y + label_size * 0.95, value, label_size, 700,
                                node.get('label_color', self.default_text), background, where, role='control')
                y += round(label_size * 1.35)
            y += 6
        fill = node.get('fill', '#ffffff')
        ops.append(('rect', 0, y, width, height, node.get('border', '#9aa5b1'), 6))
        ops.append(('rect', 1, y + 1, width - 2, height - 2, fill, 5))
        trailing = node.get('trailing')
        reserve = text_width(trailing, size) + 16 if trailing else 0
        shown = node.get('value') or node.get('placeholder')
        colour = node.get('color', self.default_text) if node.get('value') else readable_on(fill)
        lines = self._text_lines(shown, size, 400, width - 24 - reserve, 1, where)
        if lines:
            self._emit_text(ops, 12, y + height / 2 + size * 0.35, lines[0], size, 400, colour, fill, where,
                            role='demo' if node.get('value') else 'control')
        if trailing:
            self._emit_text(ops, width - 12 - text_width(trailing, size), y + height / 2 + size * 0.35, trailing, size,
                            400, readable_on(fill), fill, where, role='control')
        return y + height, ops

    def _badge(self, node, width, background, where):
        size = node.get('size', 12)
        height = size + 12
        fill = node.get('fill', '#e6eef5')
        ops = [('rect', 0, 0, width, height, fill, height / 2)]
        lines = self._text_lines(node['text'], size, 700, width - size, 1, where)
        if lines:
            measured = text_width(lines[0], size, 700)
            self._emit_text(ops, (width - measured) / 2, height / 2 + size * 0.36, lines[0], size, 700,
                            node.get('color', '#1f3b57'), fill, where, role='badge')
        return height, ops

    def _divider(self, node, width, background, where):
        return node.get('thickness', 1), [('rect', 0, 0, width, node.get('thickness', 1), node.get('color', '#d9dee4'), 0)]

    def _media(self, node, width, background, where):
        height = node.get('height', 160)
        self.media.append({'asset': node.get('asset', 'hero'), 'where': where})
        return height, [('media', 0, 0, width, height, node.get('asset', 'hero'), node.get('fill', '#e4e7eb'))]

    def _spacer(self, node, width, background, where):
        return node.get('height', 16), []

    def _progress(self, node, width, background, where):
        height = node.get('height', 8)
        ops = [('rect', 0, 0, width, height, node.get('track', '#e4e7eb'), height / 2)]
        if node.get('value', 0) > 0:
            ops.append(('rect', 0, 0, max(height, width * node['value']), height, node.get('fill', '#1f3b57'), height / 2))
        return height, ops

    def _avatar(self, node, width, background, where):
        size = node.get('size', 36)
        fill = node.get('fill', '#dbe4ee')
        ops = [('rect', 0, 0, size, size, fill, size / 2)]
        text_size = max(11, round(size * 0.38))
        measured = text_width(node['initials'], text_size, 700)
        self._emit_text(ops, (size - measured) / 2, size / 2 + text_size * 0.36, node['initials'], text_size, 700,
                        node.get('color', '#1f3b57'), fill, where, role='demo')
        return size, ops

    def _checkbox(self, node, width, background, where):
        size = node.get('size', 14)
        accent = node.get('accent', '#1f3b57')
        box = 18
        ops = [('rect', 0, 2, box, box, accent, 4)]
        ops.append(('rect', 2, 4, box - 4, box - 4, accent if node.get('checked') else '#ffffff', 2.5))
        if node.get('checked'):
            ops.append(('rect', 6, 8, box - 12, box - 12, '#ffffff', 1))
        lines = self._text_lines(node['label'], size, 400, width - 26, 3, where)
        line = round(size * 1.35)
        for i, value in enumerate(lines):
            self._emit_text(ops, 26, i * line + 2 + box / 2 + size * 0.35, value, size, 400,
                            node.get('color', self.default_text), background, where, role='control')
        return max(box + 4, len(lines) * line), ops

    def _toggle(self, node, width, background, where):
        size = node.get('size', 14)
        accent = node.get('accent', '#1f3b57')
        on = node.get('on', False)
        ops = [('rect', 0, 0, 34, 20, accent if on else '#c3cad3', 10), ('rect', 16 if on else 2, 2, 16, 16, '#ffffff', 8)]
        lines = self._text_lines(node['label'], size, 400, width - 42, 2, where)
        line = round(size * 1.35)
        for i, value in enumerate(lines):
            self._emit_text(ops, 42, i * line + 10 + size * 0.35, value, size, 400, node.get('color', self.default_text),
                            background, where, role='control')
        return max(20, len(lines) * line), ops

    def _table(self, node, width, background, where):
        size = node.get('size', 13)
        pad = node.get('row_padding', 10)
        columns = node['columns']
        weights = [c.get('weight', 1) for c in columns]
        inner = width - 16 * len(columns)
        spans = [inner * w / sum(weights) for w in weights]
        line = round(size * 1.35)
        header_fill = node.get('header_fill', '#f1f4f7')
        header_colour = node.get('header_color', self.default_text)
        border = node.get('border', '#dfe3e8')
        ops, y = [], 0

        def row(cells, fill, colour, weight, role, max_lines):
            nonlocal y
            wrapped = [self._text_lines(cell, size, weight, spans[i], max_lines, f'{where} cell "{cell[:20]}"')
                       for i, cell in enumerate(cells)]
            height = max(len(w) for w in wrapped) * line + 2 * pad
            if fill:
                ops.append(('rect', 0, y, width, height, fill, 0))
            surface = fill or background
            x = 8
            for i, lines in enumerate(wrapped):
                align = columns[i].get('align', 'left')
                for j, value in enumerate(lines):
                    measured = text_width(value, size, weight)
                    offset = {'right': spans[i] - measured, 'center': (spans[i] - measured) / 2}.get(align, 0)
                    self._emit_text(ops, x + max(0, offset), y + pad + j * line + (line - size) / 2 + size * 0.82,
                                    value, size, weight, colour, surface, where, role=role)
                x += spans[i] + 16
            y += height
            ops.append(('rect', 0, y, width, 1, border, 0))
            y += 1

        row([c['label'] for c in columns], header_fill, header_colour, 700, 'control', 2)
        for index, cells in enumerate(node['rows']):
            row(cells, node.get('stripe') if index % 2 else None, node.get('color', self.default_text), 400, 'demo', 3)
        return y, ops

    def _box(self, node, width, background, where, force_height=None):
        pad = _padding(node)
        border = node.get('border_width', 1) if 'border' in node else 0
        fill = node.get('fill')
        surface = fill or background
        inner_width = width - pad[1] - pad[3] - 2 * border
        if inner_width < 16:
            self.problem(where, f'box is only {width:.0f}px wide; its padding leaves no room for content')
            inner_width = 16
        direction = node.get('direction', 'column')
        children = node.get('children', [])
        gap = node.get('gap', 0)
        placed = []  # (dx, dy, ops)
        if direction == 'column':
            y = 0
            align = node.get('align', 'stretch')
            for i, child in enumerate(children):
                path = f'{where}.children[{i}]'
                fixed = child.get('width')
                hugging = fixed == 'hug' or fixed is None and (child['type'] in {'button', 'badge', 'avatar'} or align != 'stretch' and child['type'] != 'text')
                if type(fixed) in (int, float):
                    if fixed > inner_width + 0.5:
                        self.problem(path, f'width {fixed}px is wider than the {inner_width:.0f}px available')
                    child_width = min(fixed, inner_width)
                elif hugging:
                    child_width = min(self.intrinsic(child), inner_width)
                else:
                    child_width = inner_width
                height, ops = self.place(child, child_width, surface, path)
                offset = {'center': (inner_width - child_width) / 2, 'end': inner_width - child_width}.get(align, 0)
                placed.append((offset, y, ops))
                y += height + (gap if i < len(children) - 1 else 0)
            content = y
        elif direction == 'row':
            widths, flexible = [], []
            for i, child in enumerate(children):
                fixed = child.get('width')
                if type(fixed) in (int, float):
                    widths.append(fixed)
                elif fixed == 'fill' or child.get('grow'):
                    widths.append(0)
                    flexible.append(i)
                else:
                    widths.append(self.intrinsic(child))
            free = inner_width - sum(widths) - gap * max(0, len(children) - 1)
            if free < 0:
                # Let wrapping text give way before calling it an overflow.
                shrinkable = [i for i, c in enumerate(children) if c['type'] == 'text' and i not in flexible
                              and c.get('width') not in ('hug',) and type(c.get('width')) not in (int, float)]
                for i in shrinkable:
                    longest = max(text_width(w, children[i].get('size', 15), children[i].get('weight', 400))
                                  for w in children[i]['text'].split())
                    give = min(widths[i] - max(longest, 48), -free)
                    if give > 0:
                        widths[i] -= give
                        free += give
                if free < -0.5:
                    self.problem(where, f'row content is {-free:.0f}px wider than the {inner_width:.0f}px available; '
                                        'wrap it into a column, let text grow, or shorten labels')
                    free = 0
            if flexible:
                total = sum(children[i].get('grow', 1) or 1 for i in flexible)
                for i in flexible:
                    widths[i] = max(0, free) * (children[i].get('grow', 1) or 1) / total
                    if widths[i] < 24:
                        self.problem(f'{where}.children[{i}]', 'no space left for this flexible item')
                free = 0
            results = [self.place(child, max(widths[i], 8), surface, f'{where}.children[{i}]')
                       for i, child in enumerate(children)]
            row_height = max([h for h, _ in results] or [0])
            align = node.get('align', 'center')
            if align == 'stretch':
                results = [self.place(child, max(widths[i], 8), surface, f'{where}.children[{i}]', force_height=row_height)
                           if child['type'] == 'box' else results[i] for i, child in enumerate(children)]
            justify = node.get('justify', 'start')
            spacing = gap
            x = {'center': free / 2, 'end': free}.get(justify, 0)
            if justify == 'between' and len(children) > 1:
                spacing = gap + free / (len(children) - 1)
            for i, (height, ops) in enumerate(results):
                dy = {'center': (row_height - height) / 2, 'end': row_height - height}.get(align, 0)
                placed.append((x, dy, ops))
                x += widths[i] + spacing
            content = row_height
        else:  # grid
            columns = node.get('columns', 2)
            cell = (inner_width - gap * (columns - 1)) / columns
            y = 0
            for start in range(0, len(children), columns):
                group = children[start:start + columns]
                results = [self.place(c, cell, surface, f'{where}.children[{start + i}]') for i, c in enumerate(group)]
                height = max(h for h, _ in results)
                results = [self.place(c, cell, surface, f'{where}.children[{start + i}]', force_height=height)
                           if c['type'] == 'box' else results[i] for i, c in enumerate(group)]
                for i, (_, ops) in enumerate(results):
                    placed.append((i * (cell + gap), y, ops))
                y += height + (gap if start + columns < len(children) else 0)
            content = y
        height = max(content + pad[0] + pad[2] + 2 * border, node.get('min_height', 0), force_height or 0)
        ops = []
        radius = node.get('radius', 0)
        if border:
            ops.append(('rect', 0, 0, width, height, node['border'], radius))
            ops.append(('rect', border, border, width - 2 * border, height - 2 * border, surface, max(0, radius - border)))
        elif fill:
            ops.append(('rect', 0, 0, width, height, fill, radius))
        for dx, dy, child_ops in placed:
            ops.extend(_shift(child_ops, pad[3] + border + dx, pad[0] + border + dy))
        return height, ops


def _shift(ops, dx, dy):
    return [(op[0], op[1] + dx, op[2] + dy) + op[3:] for op in ops]


def _n(value):
    text = f'{max(0.0, float(value)):.2f}'.rstrip('0').rstrip('.')
    return text or '0'


def media_size(slot):
    """The (width, height) a media slot occupies, in canvas pixels."""
    return round(slot['width']), round(slot['height'])


def render_view(view, spec, title, assets=None):
    """One view: (svg_text, report). Problems in the report make the design unusable as is.

    assets: {(asset, width, height): png bytes} for media slots; a slot without one is drawn as a plain panel and
    reported in report['media'] with placeholder True."""
    width = VIEWS[view]['width']
    background = spec.get('background', '#ffffff')
    layout = Layout(view, spec.get('text_color', '#1f2933'))
    height, ops = layout.place(spec['root'], width, background, 'root')
    caption_size = 12
    caption_colour = readable_on(background)
    caption_y = height + 20
    # Aligned with the content's left edge, once, below the design.
    left = min(max(12, _padding(spec['root'])[3] + (spec['root'].get('border_width', 1) if 'border' in spec['root'] else 0)), 48)
    # One line when it fits; otherwise (narrow view, or the conservative estimate without Arial) the complete caption
    # wraps at word boundaries with the same margin on both sides, never past the canvas edge.
    lines = [CAPTION]
    if left + text_width(CAPTION, caption_size, 400) > width:
        lines, _ = wrap(CAPTION, caption_size, 400, width - 2 * left)
    caption_line = round(caption_size * 1.35)
    for i, line in enumerate(lines):
        layout._emit_text(ops, left, caption_y + caption_size + i * caption_line, line, caption_size, 400,
                          caption_colour, background, 'caption', role='caption')
    total = round(caption_y + caption_size + (len(lines) - 1) * caption_line + 16)
    if total > VIEWS[view]['max_height']:
        layout.problem('canvas', f'is {total}px tall; keep the {view} view under {VIEWS[view]["max_height"]}px')
        total = VIEWS[view]['max_height']
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{total}" viewBox="0 0 {width} {total}" role="img">',
             f'<title>{html.escape(title)}</title>', f'<rect x="0" y="0" width="{width}" height="{total}" fill="{background}"/>']
    slots, embedded = [], 0
    for op in ops:
        if op[0] == 'media':
            _, x, y, w, h, asset, fill = op
            slot = {'asset': asset, 'x': x, 'y': y, 'width': w, 'height': h}
            png = (assets or {}).get((asset,) + media_size(slot))
            slot['placeholder'] = png is None
            slots.append(slot)
            if png is None:
                parts.append(f'<rect x="{_n(x)}" y="{_n(y)}" width="{_n(w)}" height="{_n(h)}" rx="0" fill="{fill}"/>')
            else:
                href = IMAGE_PREFIX + base64.b64encode(png).decode('ascii')
                embedded += len(href)
                parts.append(f'<image x="{_n(x)}" y="{_n(y)}" width="{_n(w)}" height="{_n(h)}" '
                             f'preserveAspectRatio="xMidYMid slice" href="{href}"/>')
            continue
        if op[0] == 'rect':
            _, x, y, w, h, fill, radius = op
            if w <= 0 or h <= 0 or y >= total:
                continue
            if x + w > width + 0.5:
                layout.problem('canvas', f'an element extends {x + w - width:.0f}px beyond the right edge')
            parts.append(f'<rect x="{_n(x)}" y="{_n(y)}" width="{_n(w)}" height="{_n(min(h, total - y))}" '
                         f'rx="{_n(min(radius, h / 2, w / 2))}" fill="{fill}"/>')
        else:
            _, x, y, value, size, weight, colour, span = op
            if x + span > width + 0.5:
                layout.problem('canvas', f'text "{value[:30]}" extends beyond the right edge')
            parts.append(f'<text x="{_n(x)}" y="{_n(y)}" textLength="{_n(span)}" lengthAdjust="spacingAndGlyphs" '
                         f'font-family="{FONT}" font-size="{_n(size)}" font-weight="{weight}" fill="{colour}">'
                         f'{html.escape(value, quote=False)}</text>')
    parts.append('</svg>')
    if len(parts) > MAX_ELEMENTS:
        layout.problem('canvas', f'{len(parts)} drawing elements; simplify to under {MAX_ELEMENTS}')
    svg = ''.join(parts)
    if not layout.problems:
        if len(svg.encode()) - embedded > MAX_SOURCE_BYTES:
            layout.problem('canvas', 'the drawing exceeds the 256 KB source limit; simplify it')
        else:
            validate_svg(svg.encode())  # the same allowlist the raster worker and draft import enforce
    return svg, {'width': width, 'height': total, 'problems': layout.problems, 'texts': layout.texts,
                 'metrics': metrics(False).name, 'elements': len(parts), 'media': slots}
