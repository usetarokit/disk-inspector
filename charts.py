"""High-DPI, zero-dependency Tkinter Canvas chart widgets for TaroKit Disk Inspector."""

import tkinter as tk
import unicodedata

import i18n

BG = '#f7f5f9'
PANEL = '#ffffff'
LINE = '#ded8e5'
INK = '#30263b'
MUTED = '#685e72'
ACCENT = '#694b88'
TRACK = '#ede8f2'
TRACK_LINE = '#d5cbe0'
HOVER_BG = '#f4eff9'

# Data colours: ten hues spread around the wheel, each dark enough to carry white labels.
# Brand purple stays for buttons and the sidebar; charts use these so neighbouring items differ.
PALETTE = (
    '#5458cf',  # indigo
    '#d4700f',  # amber orange
    '#18936a',  # emerald
    '#d24c4a',  # coral red
    '#2a82c2',  # sky blue
    '#8957cc',  # violet
    '#0f8b8a',  # teal
    '#c23f78',  # rose
    '#a9810f',  # gold
    '#4a5d7e',  # slate
)
VERDICT_COLORS = {'green': '#2d8a56', 'amber': '#d0821b', 'red': '#c83737'}
AGE_COLORS = ('#8e73ad', '#694b88', '#c97a16', '#c83737')

_ZERO_AXIS = '#cfc5da'
_TOOLTIP_BG = '#302639'
_LEGEND_ACTIVE_BG = '#eae1f4'


def squarify(values, x, y, w, h):
    """Squarified treemap layout (Bruls, Huizing, van Wijk 2000).

    values must be sorted from largest to smallest. Returns one (x, y, w, h) per value,
    in the same order, filling the rectangle with tiles kept as close to square as possible.
    """
    values = [max(0.0, float(v)) for v in values]
    total = sum(values)
    rects = [(x, y, 0.0, 0.0)] * len(values)
    if total <= 0 or w <= 0 or h <= 0:
        return rects
    scale = w * h / total
    areas = [v * scale for v in values]

    def worst(row, length):
        s = sum(row)
        if s <= 0 or length <= 0:
            return float('inf')
        return max(max(length * length * r / (s * s), (s * s) / (length * length * r)) for r in row if r > 0)

    i = 0
    n = len(areas)
    while i < n:
        if areas[i] <= 0:
            i += 1
            continue
        length = min(w, h)
        start = i
        row = [areas[i]]
        i += 1
        while i < n and areas[i] > 0 and worst(row + [areas[i]], length) <= worst(row, length):
            row.append(areas[i])
            i += 1
        s = sum(row)
        if w >= h:
            col_w = s / h if h else 0.0
            yy = y
            for k, a in enumerate(row):
                rh = a / col_w if col_w else 0.0
                rects[start + k] = (x, yy, col_w, rh)
                yy += rh
            x += col_w
            w -= col_w
        else:
            row_h = s / w if w else 0.0
            xx = x
            for k, a in enumerate(row):
                rw = a / row_h if row_h else 0.0
                rects[start + k] = (xx, y, rw, row_h)
                xx += rw
            y += row_h
            h -= row_h
    return rects


def paint_tile(canvas, x0, y0, x1, y1, *, color, title, subtitle='', caption='', tag, font, scale, gap=2):
    """Draw one treemap tile with a white gap around it and as many label lines as fit.

    Returns (box_tag, text_tag or None). scale converts 96-DPI units to pixels.
    """
    half = gap / 2.0
    bx0, by0, bx1, by1 = x0 + half, y0 + half, x1 - half, y1 - half
    box_tag, text_tag = f'{tag}_box', f'{tag}_txt'
    if bx1 - bx0 < 1 or by1 - by0 < 1:
        return box_tag, None
    canvas.create_rectangle(bx0, by0, bx1, by1, fill=color, outline=color, width=1, tags=(tag, box_tag))
    w, h = bx1 - bx0, by1 - by0
    if w < scale(40) or h < scale(17):
        return box_tag, None
    big = w > scale(170) and h > scale(78)
    size = 11 if big else 9
    pad = scale(8 if big else 6)
    room = w - pad * 2
    line_y = by0 + scale(6 if big else 4)
    name = _clip_text(title, room, scale(size * 0.74), scale(size * 1.4))
    canvas.create_text(bx0 + pad, line_y, text=name, anchor='nw', fill='white',
                       font=(font, size, 'bold'), tags=(tag, text_tag))
    line_y += scale(size * 1.9)
    if subtitle and h > line_y - by0 + scale(13):
        sub = _clip_text(subtitle, room, scale(8 * 0.72), scale(8 * 1.38))
        canvas.create_text(bx0 + pad, line_y, text=sub, anchor='nw', fill='white',
                           font=(font, 9 if big else 8), tags=(tag, text_tag))
        line_y += scale(16 if big else 14)
    if caption and h > line_y - by0 + scale(13):
        cap = _clip_text(caption, room, scale(8 * 0.72), scale(8 * 1.38))
        canvas.create_text(bx0 + pad, line_y, text=cap, anchor='nw', fill='#f1ecf7',
                           font=(font, 8), tags=(tag, text_tag))
    return box_tag, text_tag


def px(widget, units):
    """Convert a 96-DPI layout measurement using Tk's pixels-per-point scale."""
    return round(units * float(widget.tk.call('tk', 'scaling')) * 72 / 96)


def ui_font():
    return i18n.ui_font()


def _char_width(ch, narrow_w, wide_w):
    if unicodedata.east_asian_width(ch) in ('W', 'F'):
        return wide_w
    if ch in 'ijlI1.,:;|! \'-':
        return narrow_w * 0.55
    if ch in 'MWmw@#%&':
        return narrow_w * 1.28
    return narrow_w


def _estimate_width(text, narrow_w, wide_w):
    return sum(_char_width(ch, narrow_w, wide_w) for ch in text)


def _clip_text(text, max_px, narrow_w, wide_w):
    if not text or max_px <= 0:
        return ''
    total = 0.0
    for ch in text:
        total += _char_width(ch, narrow_w, wide_w)
    if total <= max_px:
        return text
    ellipsis_w = max(narrow_w, wide_w * 0.8)
    budget = max(0.0, max_px - ellipsis_w)
    used = 0.0
    out = []
    for ch in text:
        w = _char_width(ch, narrow_w, wide_w)
        if used + w > budget:
            break
        out.append(ch)
        used += w
    if not out:
        return text[0] + '…'
    return ''.join(out).rstrip() + '…'


def clamp_tooltip(tip, x, y, offset_x=14, offset_y=16):
    """Position tooltip near (x, y) while flipping away from right/bottom screen edges."""
    tip.update_idletasks()
    tw = tip.winfo_reqwidth()
    th = tip.winfo_reqheight()
    sw = tip.winfo_screenwidth()
    sh = tip.winfo_screenheight()
    tx = x + offset_x
    ty = y + offset_y
    if tx + tw > sw - 8:
        tx = max(4, x - tw - offset_x)
    if ty + th > sh - 8:
        ty = max(4, y - th - offset_y)
    tip.geometry(f'+{tx}+{ty}')


class ChartCanvas(tk.Canvas):
    """Interactive, DPI-aware Tkinter Canvas supporting stacked, ranked bar, diverging, and gauge charts."""

    def __init__(self, master, height=76, **kwargs):
        defaults = {
            'bg': PANEL,
            'highlightthickness': 1,
            'highlightbackground': LINE,
            'bd': 0,
        }
        defaults.update(kwargs)
        super().__init__(master, height=px(master, height), **defaults)
        self._spec = None
        self._hits = {}
        self._hit_meta = {}
        self._tooltips = {}
        self._hover_tag = None
        self._hover_kind = None
        self._tooltip_win = None
        self._on_click = None
        self._last_width = -1

        self.bind('<Configure>', self._on_configure)
        self.bind('<Motion>', self._on_motion)
        self.bind('<Leave>', self._on_leave)
        self.bind('<Button-1>', self._on_click_event)
        self.bind('<Destroy>', self._on_destroy)

    def _px(self, units):
        return px(self, units)

    def _set_height(self, target_h):
        target_h = max(1, int(target_h))
        try:
            current_h = int(float(self.cget('height')))
        except (ValueError, tk.TclError):
            current_h = -1
        if current_h != target_h:
            self.configure(height=target_h)

    def hide_tooltip(self):
        if self._tooltip_win is not None:
            try:
                self._tooltip_win.destroy()
            except tk.TclError:
                pass
            self._tooltip_win = None

    def _show_tooltip(self, x, y, text):
        font = ui_font()
        if self._tooltip_win is None or not self._tooltip_win.winfo_exists():
            tip = tk.Toplevel(self.winfo_toplevel())
            tip.overrideredirect(True)
            tip.attributes('-topmost', True)
            lbl = tk.Label(
                tip,
                text=text,
                bg=_TOOLTIP_BG,
                fg='white',
                font=(font, 8),
                justify='left',
                padx=8,
                pady=5,
            )
            lbl.pack()
            tip._label = lbl
            self._tooltip_win = tip
        else:
            self._tooltip_win._label.configure(text=text, font=(font, 8))
        clamp_tooltip(self._tooltip_win, x, y)

    def clear(self):
        self._spec = None
        self._hits.clear()
        self._hit_meta.clear()
        self._tooltips.clear()
        self._hover_tag = None
        self._hover_kind = None
        self._on_click = None
        self._last_width = -1
        self.configure(cursor='')
        self.delete('all')
        self.hide_tooltip()

    # ------------------------------------------------------------------
    # Public chart setters
    # ------------------------------------------------------------------

    def set_stacked(
        self,
        title,
        segments,
        *,
        total=None,
        right_text='',
        height=76,
        on_click=None,
        empty_text='',
        highlight_ratio=None,
        highlight_color='#30263b',
    ):
        self._spec = (
            'stacked',
            {
                'title': title,
                'segments': list(segments or ()),
                'total': total,
                'right_text': right_text,
                'height': height,
                'on_click': on_click,
                'empty_text': empty_text,
                'highlight_ratio': highlight_ratio,
                'highlight_color': highlight_color,
            },
        )
        self._on_click = on_click
        self._last_width = -1
        self._redraw()

    def set_bars(
        self,
        title,
        items,
        *,
        right_text='',
        max_items=8,
        on_click=None,
        empty_text='',
        compact=False,
    ):
        self._spec = (
            'bars',
            {
                'title': title,
                'items': list(items or ()),
                'right_text': right_text,
                'max_items': max(1, int(max_items)),
                'on_click': on_click,
                'empty_text': empty_text,
                'compact': bool(compact),
            },
        )
        self._on_click = on_click
        self._last_width = -1
        self._redraw()

    def set_treemap(
        self,
        title,
        items,
        *,
        right_text='',
        height=220,
        on_click=None,
        empty_text='',
    ):
        """Squarified treemap: area = value. items: key, label, value, color, subtitle, caption, tooltip."""
        self._spec = (
            'treemap',
            {
                'title': title,
                'items': [it for it in (items or ()) if float(it.get('value') or 0) > 0],
                'right_text': right_text,
                'height': height,
                'on_click': on_click,
                'empty_text': empty_text,
            },
        )
        self._on_click = on_click
        self._last_width = -1
        self._redraw()

    def set_diverging(
        self,
        title,
        items,
        *,
        right_text='',
        max_items=8,
        on_click=None,
        empty_text='',
        pos_color='#c83737',
        neg_color='#2d8a56',
    ):
        self._spec = (
            'diverging',
            {
                'title': title,
                'items': list(items or ()),
                'right_text': right_text,
                'max_items': max(1, int(max_items)),
                'on_click': on_click,
                'empty_text': empty_text,
                'pos_color': pos_color,
                'neg_color': neg_color,
            },
        )
        self._on_click = on_click
        self._last_width = -1
        self._redraw()

    def set_gauge(
        self,
        title,
        segments,
        target_value,
        *,
        right_text='',
        on_click=None,
        empty_text='',
    ):
        self._spec = (
            'gauge',
            {
                'title': title,
                'segments': list(segments or ()),
                'target_value': target_value,
                'right_text': right_text,
                'on_click': on_click,
                'empty_text': empty_text,
            },
        )
        self._on_click = on_click
        self._last_width = -1
        self._redraw()

    # ------------------------------------------------------------------
    # Event handling
    # ------------------------------------------------------------------

    def _on_configure(self, event):
        if self._spec is not None and event.width != self._last_width:
            self._redraw(width=event.width)

    def _on_destroy(self, event):
        if event.widget is self:
            self.hide_tooltip()

    def _tag_at_cursor(self):
        for tag in self.gettags('current'):
            if tag in self._hit_meta or tag in self._hits or tag in self._tooltips:
                return tag
        return None

    def _restore_hover(self, tag):
        meta = self._hit_meta.get(tag)
        if not meta:
            return
        kind = meta['kind']
        if kind == 'tile':
            self.itemconfigure(meta['box'], outline=meta['color'], width=1)
            return
        if kind == 'seg':
            self.itemconfigure(meta['box'], outline=meta['base_outline'], width=meta['base_width'])
            if meta.get('active'):
                self.tag_raise(meta['box'])
                if meta.get('txt'):
                    self.tag_raise(meta['txt'])
        elif kind in ('row', 'legend'):
            self.itemconfigure(meta['bg'], fill=meta['base_fill'])

    def _apply_hover(self, tag):
        meta = self._hit_meta.get(tag)
        if not meta:
            return
        kind = meta['kind']
        if kind == 'tile':
            self.itemconfigure(meta['box'], outline=INK, width=3)
            self.tag_raise(meta['box'])
            if meta.get('txt'):
                self.tag_raise(meta['txt'])
            return
        if kind == 'seg':
            self.itemconfigure(meta['box'], outline=INK, width=2)
            self.tag_raise(meta['box'])
            if meta.get('txt'):
                self.tag_raise(meta['txt'])
            if self.find_withtag('target_marker'):
                self.tag_raise('target_marker')
        elif kind in ('row', 'legend'):
            self.itemconfigure(meta['bg'], fill=HOVER_BG)

    def _on_motion(self, event):
        tag = self._tag_at_cursor()
        if tag != self._hover_tag:
            if self._hover_tag is not None:
                self._restore_hover(self._hover_tag)
            self._hover_tag = tag
            meta = self._hit_meta.get(tag) if tag else None
            self._hover_kind = meta['kind'] if meta else None
            if tag is not None:
                clickable = self._on_click is not None and tag in self._hits and self._hits[tag] is not None
                self.configure(cursor='hand2' if clickable else '')
                self._apply_hover(tag)
            else:
                self.configure(cursor='')
                self.hide_tooltip()
        if tag and tag in self._tooltips and self._tooltips[tag]:
            self._show_tooltip(event.x_root, event.y_root, self._tooltips[tag])
        else:
            self.hide_tooltip()

    def _on_leave(self, _event):
        if self._hover_tag is not None:
            self._restore_hover(self._hover_tag)
            self._hover_tag = None
            self._hover_kind = None
        self.configure(cursor='')
        self.hide_tooltip()

    def _on_click_event(self, _event):
        if self._on_click is None:
            return
        tag = self._tag_at_cursor()
        if tag in self._hits and self._hits[tag] is not None:
            key = self._hits[tag]
            cb = self._on_click
            self.hide_tooltip()
            cb(key)

    # ------------------------------------------------------------------
    # Rendering dispatch & helpers
    # ------------------------------------------------------------------

    def _redraw(self, width=None):
        self.delete('all')
        self._hits.clear()
        self._hit_meta.clear()
        self._tooltips.clear()
        self._hover_tag = None
        self._hover_kind = None
        self.configure(cursor='')
        self.hide_tooltip()

        if self._spec is None:
            return

        canvas_w = int(width) if width is not None else self.winfo_width()
        self._last_width = canvas_w
        kind, params = self._spec
        if kind == 'stacked':
            self._draw_stacked(canvas_w, params)
        elif kind == 'bars':
            self._draw_bars(canvas_w, params)
        elif kind == 'diverging':
            self._draw_diverging(canvas_w, params)
        elif kind == 'gauge':
            self._draw_gauge(canvas_w, params)
        elif kind == 'treemap':
            self._draw_treemap(canvas_w, params)

    def _draw_header(self, canvas_w, title, right_text, font):
        pad_x = self._px(12)
        y = self._px(9)
        if title:
            self.create_text(pad_x, y, text=title, anchor='nw', fill=MUTED, font=(font, 9))
        if right_text and canvas_w >= self._px(80):
            self.create_text(canvas_w - pad_x, y, text=right_text, anchor='ne', fill=INK, font=(font, 9, 'bold'))

    def _draw_empty(self, canvas_w, title, right_text, empty_text, font):
        self._set_height(self._px(56))
        if canvas_w < self._px(40):
            return
        self._draw_header(canvas_w, title, right_text, font)
        if empty_text:
            self.create_text(self._px(12), self._px(31), text=empty_text, anchor='nw', fill=MUTED, font=(font, 9))

    def _draw_legend(self, canvas_w, segments, start_y, base_height, font, on_click):
        pad_x = self._px(12)
        sw = self._px(9)
        line_h = self._px(18)
        lx = pad_x
        ly = start_y
        max_x = canvas_w - pad_x
        has_any = False

        for idx, seg in enumerate(segments):
            legend_text = seg.get('legend_text')
            if legend_text is None:
                legend_text = seg.get('label', '')
            if not legend_text:
                continue
            has_any = True
            ltag = f'leg_{idx}'
            color = seg.get('color') or PALETTE[idx % len(PALETTE)]
            outline = seg.get('outline', '')
            active = bool(seg.get('active', False))
            key = seg.get('key')
            tooltip = seg.get('tooltip')

            tid = self.create_text(
                lx + sw + self._px(5),
                ly + self._px(1),
                text=legend_text,
                anchor='nw',
                fill=INK if active else MUTED,
                font=(font, 8, 'bold') if active else (font, 8),
                tags=(ltag,),
            )
            bbox = self.bbox(tid)
            text_w = (bbox[2] - bbox[0]) if bbox else self._px(48)
            item_w = sw + self._px(5) + text_w + self._px(6)

            if lx > pad_x and lx + item_w > max_x:
                lx = pad_x
                ly += line_h
                self.coords(tid, lx + sw + self._px(5), ly + self._px(1))

            base_bg = _LEGEND_ACTIVE_BG if active else PANEL
            bg_id = self.create_rectangle(
                lx - self._px(3),
                ly - self._px(1),
                lx + item_w - self._px(2),
                ly + line_h - self._px(2),
                fill=base_bg,
                outline='',
                tags=(ltag, f'{ltag}_bg'),
            )
            sw_y = ly + self._px(3)
            sw_id = self.create_rectangle(
                lx,
                sw_y,
                lx + sw,
                sw_y + sw,
                fill=color,
                outline=outline,
                width=1 if outline else 0,
                tags=(ltag,),
            )
            self.tag_lower(bg_id, sw_id)
            self.tag_raise(tid, bg_id)

            if on_click is not None and key is not None:
                self._hits[ltag] = key
            if tooltip:
                self._tooltips[ltag] = tooltip
            self._hit_meta[ltag] = {
                'kind': 'legend',
                'bg': f'{ltag}_bg',
                'base_fill': base_bg,
            }
            lx += item_w + self._px(8)

        needed_h = (ly + line_h + self._px(6)) if has_any else (start_y + self._px(4))
        self._set_height(max(self._px(base_height), needed_h))

    def _draw_stacked_segments(self, segments, denom, bar_x0, bar_y0, bar_w, bar_h, font, on_click):
        bar_x1 = bar_x0 + bar_w
        bar_y1 = bar_y0 + bar_h
        self.create_rectangle(bar_x0, bar_y0, bar_x1, bar_y1, fill=TRACK, outline=TRACK_LINE, width=1)

        cum_val = 0.0
        drawn_count = 0
        active_raises = []

        for idx, seg in enumerate(segments):
            val = max(0.0, float(seg.get('value') or 0))
            if val <= 0:
                continue
            prev_x = bar_x0 + bar_w * min(1.0, cum_val / denom)
            cum_val += val
            next_x = bar_x0 + bar_w * min(1.0, cum_val / denom)
            if next_x <= prev_x and prev_x < bar_x1:
                next_x = min(bar_x1, prev_x + 1.0)
            seg_w = next_x - prev_x
            if seg_w <= 0:
                continue

            stag = f'seg_{idx}'
            color = seg.get('color') or PALETTE[idx % len(PALETTE)]
            active = bool(seg.get('active', False))
            seg_outline = seg.get('outline', '')
            base_outline = INK if active else seg_outline
            base_width = 2 if active else (1 if seg_outline else 0)

            self.create_rectangle(
                prev_x,
                bar_y0,
                next_x,
                bar_y1,
                fill=color,
                outline=base_outline,
                width=base_width,
                tags=(stag, f'{stag}_box'),
            )
            if drawn_count > 0:
                self.create_line(prev_x, bar_y0 + 1, prev_x, bar_y1 - 1, fill='white', width=1)

            txt_tag = None
            pct = (val / denom) * 100.0
            if seg_w > self._px(42):
                pct_label = f'{pct:.0f}%' if pct >= 10.0 else f'{pct:.1f}%'
                txt_tag = f'{stag}_txt'
                self.create_text(
                    prev_x + seg_w / 2.0,
                    (bar_y0 + bar_y1) / 2.0,
                    text=pct_label,
                    anchor='center',
                    fill='white',
                    font=(font, 8, 'bold'),
                    tags=(stag, txt_tag),
                )

            key = seg.get('key')
            tooltip = seg.get('tooltip')
            if on_click is not None and key is not None:
                self._hits[stag] = key
            if tooltip:
                self._tooltips[stag] = tooltip
            self._hit_meta[stag] = {
                'kind': 'seg',
                'box': f'{stag}_box',
                'txt': txt_tag,
                'base_outline': base_outline,
                'base_width': base_width,
                'active': active,
            }
            if active:
                active_raises.append((f'{stag}_box', txt_tag))
            drawn_count += 1

        for box_tag, txt_tag in active_raises:
            self.tag_raise(box_tag)
            if txt_tag:
                self.tag_raise(txt_tag)

    # ------------------------------------------------------------------
    # Concrete chart painters
    # ------------------------------------------------------------------

    def _draw_stacked(self, canvas_w, p):
        font = ui_font()
        segments = p['segments']
        seg_sum = sum(max(0.0, float(s.get('value') or 0)) for s in segments)
        denom = float(p['total']) if p['total'] is not None else seg_sum

        if denom <= 0:
            self._draw_empty(canvas_w, p['title'], p['right_text'], p['empty_text'], font)
            return

        if canvas_w < self._px(40):
            self._set_height(self._px(p['height']))
            return

        self._draw_header(canvas_w, p['title'], p['right_text'], font)
        pad_x = self._px(12)
        bar_w = max(self._px(20), canvas_w - pad_x * 2)
        bar_y0 = self._px(30)
        bar_h = self._px(17)
        bar_y1 = bar_y0 + bar_h

        self._draw_stacked_segments(segments, denom, pad_x, bar_y0, bar_w, bar_h, font, p['on_click'])

        highlight_ratio = p['highlight_ratio']
        if highlight_ratio is not None:
            hr = max(0.0, min(1.0, float(highlight_ratio)))
            hy0 = bar_y1 + self._px(2)
            hy1 = hy0 + max(2, self._px(3))
            if hr > 0:
                hw = min(bar_w, max(self._px(2), bar_w * hr))
                self.create_rectangle(pad_x, hy0, pad_x + hw, hy1, fill=p['highlight_color'], outline='')
            legend_y = hy1 + self._px(4)
        else:
            legend_y = bar_y1 + self._px(5)

        self._draw_legend(canvas_w, segments, legend_y, p['height'], font, p['on_click'])

    def _draw_bars(self, canvas_w, p):
        font = ui_font()
        shown = p['items'][:p['max_items']]
        compact = p['compact']
        row_h_units = 22 if compact else 24

        if not shown:
            self._draw_empty(canvas_w, p['title'], p['right_text'], p['empty_text'], font)
            return

        desired_h = self._px(30 + len(shown) * row_h_units + 8)
        self._set_height(desired_h)
        if canvas_w < self._px(60):
            return

        self._draw_header(canvas_w, p['title'], p['right_text'], font)
        pad_x = self._px(12)
        row_h = self._px(row_h_units)
        font_sz = 8 if compact else 9
        narrow_w = self._px(font_sz * 0.72)
        wide_w = self._px(font_sz * 1.38)

        label_w = min(self._px(140), max(self._px(60), int(canvas_w * 0.30)))
        val_narrow = self._px(font_sz * 0.68)
        val_wide = self._px(font_sz * 1.30)
        est_val_w = max(
            (_estimate_width(str(it.get('value_text', '')), val_narrow, val_wide) for it in shown),
            default=self._px(72),
        )
        val_w = min(max(self._px(72), int(est_val_w) + self._px(8)), max(self._px(72), int(canvas_w * 0.36)))

        bar_x0 = pad_x + label_w + self._px(8)
        bar_x1 = canvas_w - pad_x - val_w - self._px(8)
        bar_w = max(self._px(20), bar_x1 - bar_x0)
        bar_h = self._px(10 if compact else 12)
        max_val = max((max(0.0, float(it.get('value') or 0)) for it in shown), default=0.0)
        on_click = p['on_click']

        for idx, item in enumerate(shown):
            tag = f'bar_{idx}'
            y0 = self._px(30) + idx * row_h
            y1 = y0 + row_h - self._px(2)
            cy = (y0 + y1) / 2.0

            self.create_rectangle(
                self._px(6), y0, canvas_w - self._px(6), y1,
                fill=PANEL, outline='', tags=(tag, f'{tag}_bg'),
            )
            label = _clip_text(str(item.get('label', '')), label_w, narrow_w, wide_w)
            self.create_text(
                pad_x, cy, text=label, anchor='w', fill=INK,
                font=(font, font_sz), tags=(tag,),
            )

            by0 = cy - bar_h / 2.0
            by1 = cy + bar_h / 2.0
            self.create_rectangle(
                bar_x0, by0, bar_x0 + bar_w, by1,
                fill=TRACK, outline=TRACK_LINE, width=1, tags=(tag,),
            )
            val = max(0.0, float(item.get('value') or 0))
            if val > 0 and max_val > 0:
                fill_w = min(bar_w, max(self._px(3), bar_w * (val / max_val)))
                color = item.get('color') or PALETTE[idx % len(PALETTE)]
                self.create_rectangle(
                    bar_x0, by0, bar_x0 + fill_w, by1,
                    fill=color, outline='', tags=(tag,),
                )

            vtext = str(item.get('value_text', ''))
            if vtext:
                self.create_text(
                    canvas_w - pad_x, cy, text=vtext, anchor='e', fill=MUTED,
                    font=(font, font_sz), tags=(tag,),
                )

            key = item.get('key')
            tooltip = item.get('tooltip')
            if on_click is not None and key is not None:
                self._hits[tag] = key
            if tooltip:
                self._tooltips[tag] = tooltip
            self._hit_meta[tag] = {'kind': 'row', 'bg': f'{tag}_bg', 'base_fill': PANEL}

    def _draw_treemap(self, canvas_w, p):
        font = ui_font()
        items = sorted(p['items'], key=lambda it: float(it.get('value') or 0), reverse=True)
        if not items:
            self._draw_empty(canvas_w, p['title'], p['right_text'], p['empty_text'], font)
            return
        self._set_height(self._px(p['height']))
        if canvas_w < self._px(80):
            return
        self._draw_header(canvas_w, p['title'], p['right_text'], font)
        x0, y0 = self._px(8), self._px(28)
        w = canvas_w - self._px(16)
        h = self._px(p['height']) - y0 - self._px(8)
        if w <= 0 or h <= 0:
            return
        rects = squarify([it['value'] for it in items], x0, y0, w, h)
        on_click = p['on_click']
        for idx, (item, (rx, ry, rw, rh)) in enumerate(zip(items, rects)):
            if rw <= 0 or rh <= 0:
                continue
            tag = f'tile_{idx}'
            color = item.get('color') or PALETTE[idx % len(PALETTE)]
            box, txt = paint_tile(
                self, rx, ry, rx + rw, ry + rh, color=color, title=str(item.get('label', '')),
                subtitle=str(item.get('subtitle', '')), caption=str(item.get('caption', '')),
                tag=tag, font=font, scale=self._px,
            )
            key = item.get('key')
            if on_click is not None and key is not None:
                self._hits[tag] = key
            if item.get('tooltip'):
                self._tooltips[tag] = item['tooltip']
            self._hit_meta[tag] = {'kind': 'tile', 'box': box, 'txt': txt, 'color': color}

    def _draw_diverging(self, canvas_w, p):
        font = ui_font()
        shown = p['items'][:p['max_items']]
        row_h_units = 24

        if not shown:
            self._draw_empty(canvas_w, p['title'], p['right_text'], p['empty_text'], font)
            return

        desired_h = self._px(30 + len(shown) * row_h_units + 8)
        self._set_height(desired_h)
        if canvas_w < self._px(80):
            return

        self._draw_header(canvas_w, p['title'], p['right_text'], font)
        pad_x = self._px(12)
        row_h = self._px(row_h_units)
        narrow_w = self._px(9 * 0.72)
        wide_w = self._px(9 * 1.38)

        label_w = min(self._px(170), max(self._px(70), int(canvas_w * 0.34)))
        est_val_w = max(
            (_estimate_width(str(it.get('value_text', '')), self._px(6.2), self._px(11.5)) for it in shown),
            default=self._px(95),
        )
        val_w = min(max(self._px(95), int(est_val_w) + self._px(6)), max(self._px(95), int(canvas_w * 0.28)))

        area_x0 = pad_x + label_w + self._px(8)
        area_x1 = canvas_w - pad_x - val_w - self._px(8)
        area_w = max(self._px(36), area_x1 - area_x0)
        zero_x = area_x0 + area_w / 2.0
        half_w = max(self._px(10), area_w / 2.0 - self._px(2))
        bar_h = self._px(12)

        max_abs = max((abs(float(it.get('delta') or 0)) for it in shown), default=0.0)
        pos_color = p['pos_color']
        neg_color = p['neg_color']
        on_click = p['on_click']

        for idx, item in enumerate(shown):
            tag = f'div_{idx}'
            y0 = self._px(30) + idx * row_h
            y1 = y0 + row_h - self._px(2)
            cy = (y0 + y1) / 2.0

            self.create_rectangle(
                self._px(6), y0, canvas_w - self._px(6), y1,
                fill=PANEL, outline='', tags=(tag, f'{tag}_bg'),
            )
            label = _clip_text(str(item.get('label', '')), label_w, narrow_w, wide_w)
            self.create_text(
                pad_x, cy, text=label, anchor='w', fill=INK,
                font=(font, 9), tags=(tag,),
            )

            by0 = cy - bar_h / 2.0
            by1 = cy + bar_h / 2.0
            self.create_rectangle(
                area_x0, by0, area_x0 + area_w, by1,
                fill=TRACK, outline='', tags=(tag,),
            )

            delta = float(item.get('delta') or 0)
            if delta != 0 and max_abs > 0:
                extent = min(half_w, max(self._px(3), half_w * (abs(delta) / max_abs)))
                if delta > 0:
                    self.create_rectangle(zero_x, by0, zero_x + extent, by1, fill=pos_color, outline='', tags=(tag,))
                else:
                    self.create_rectangle(zero_x - extent, by0, zero_x, by1, fill=neg_color, outline='', tags=(tag,))

            vtext = str(item.get('value_text', ''))
            if vtext:
                vcolor = pos_color if delta > 0 else neg_color if delta < 0 else MUTED
                self.create_text(
                    canvas_w - pad_x, cy, text=vtext, anchor='e', fill=vcolor,
                    font=(font, 9), tags=(tag,),
                )

            key = item.get('key')
            tooltip = item.get('tooltip')
            if on_click is not None and key is not None:
                self._hits[tag] = key
            if tooltip:
                self._tooltips[tag] = tooltip
            self._hit_meta[tag] = {'kind': 'row', 'bg': f'{tag}_bg', 'base_fill': PANEL}

        axis_top = self._px(28)
        axis_bottom = self._px(30) + len(shown) * row_h - self._px(2)
        self.create_line(zero_x, axis_top, zero_x, axis_bottom, fill=_ZERO_AXIS, width=1)

    def _draw_gauge(self, canvas_w, p):
        font = ui_font()
        segments = p['segments']
        target = max(0.0, float(p['target_value'] or 0))
        seg_sum = sum(max(0.0, float(s.get('value') or 0)) for s in segments)
        denom = max(target, seg_sum)

        if denom <= 0:
            self._draw_empty(canvas_w, p['title'], p['right_text'], p['empty_text'], font)
            return

        if canvas_w < self._px(40):
            self._set_height(self._px(78))
            return

        self._draw_header(canvas_w, p['title'], p['right_text'], font)
        pad_x = self._px(12)
        bar_w = max(self._px(20), canvas_w - pad_x * 2)
        bar_y0 = self._px(32)
        bar_h = self._px(18)
        bar_y1 = bar_y0 + bar_h

        self._draw_stacked_segments(segments, denom, pad_x, bar_y0, bar_w, bar_h, font, p['on_click'])

        if target > 0:
            ratio = min(1.0, target / denom)
            tx = pad_x + bar_w * ratio
            overhang = self._px(2)
            self.create_line(
                tx, bar_y0 - overhang, tx, bar_y1 + overhang,
                fill=INK, width=2, tags=('target_marker',),
            )
            if ratio < 0.999:
                cap = self._px(3)
                self.create_polygon(
                    tx - cap, bar_y0 - overhang - cap,
                    tx + cap, bar_y0 - overhang - cap,
                    tx, bar_y0 - overhang + 1,
                    fill=INK, outline='', tags=('target_marker',),
                )
            self.tag_raise('target_marker')

        legend_y = bar_y1 + self._px(6)
        self._draw_legend(canvas_w, segments, legend_y, 78, font, p['on_click'])


class MiniBar(tk.Canvas):
    """Ultra-sleek 4px-tall progress bar widget for the bottom of KPI cards."""

    def __init__(self, master, height=None, **kwargs):
        bar_h = max(2, px(master, 4)) if height is None else max(1, int(height))
        defaults = {
            'bg': TRACK,
            'highlightthickness': 0,
            'bd': 0,
        }
        defaults.update(kwargs)
        super().__init__(master, height=bar_h, **defaults)
        self._ratio = 0.0
        self._color = ACCENT
        self.bind('<Configure>', self._redraw)

    def set_ratio(self, ratio, color=ACCENT):
        try:
            value = float(ratio or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        self._ratio = max(0.0, min(1.0, value))
        self._color = color or ACCENT
        self._redraw()

    def _redraw(self, _event=None):
        self.delete('all')
        w = self.winfo_width()
        h = self.winfo_height()
        if w <= 1 or h <= 0:
            return
        self.create_rectangle(0, 0, w, h, fill=TRACK, outline='')
        if self._ratio > 0:
            fill_w = min(w, max(2, round(w * self._ratio)))
            self.create_rectangle(0, 0, fill_w, h, fill=self._color, outline='')
