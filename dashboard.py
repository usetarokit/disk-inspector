"""Dashboard: the landing page. It summarizes saved results and links to the other pages.

Nothing is deleted from here, and opening the page never scans or measures anything. Data is
read when the page is shown or when some work finishes; there is no timer. Each section is
redrawn only when what it shows has changed, and charts are drawn on canvases so a redraw
creates few widgets.
"""

import os
import shutil
import time
import tkinter as tk
import tkinter.font as tkfont
from datetime import datetime
from tkinter import ttk

import dashboard_data
import devpages
from devpages import BG, INK, LINE, MUTED, PANEL, Page, load_settings, pretty, stamp, ui_font
from i18n import t

STEP_MS = 300
WIDE = 900  # canvas px at 100% scaling: two-column layout and four metric tiles above this width
REFRESH_STEPS = ('quick', 'projects', 'ai', 'games')
STALE_DAYS = 7
GAP, PAD = 12, 16
DRIVE_ROW, USAGE_ROW, GROWTH_ROWS = 30, 42, 3

ACCENT, GREEN, AMBER, RED, BLUE, GRAY = '#694b88', '#2d8a56', '#c97a16', '#c83737', '#2f6fb2', '#8d8798'
HOVER, TRACK, SOFT, GRID = '#faf7fc', '#eee9f2', '#efe7f7', '#f2eef5'
PILLS = {'full': ('#fdeceb', '#8b1d1d'), 'warn': ('#fff5e3', '#7c4a03'), 'ok': ('#e8f7ee', '#14532d')}
CHIPS = {'wait': ('○', '#f1edf4', MUTED), 'run': ('◐', ACCENT, '#ffffff'),
         'done': ('✓', '#e8f7ee', '#14532d'), 'skip': ('–', '#f1edf4', GRAY)}
TIP_COLORS = {'full_drive': RED, 'games_full_drive': AMBER, 'need_scan': GRAY, 'need_compare': GRAY}


def usage_color(ratio):
    if ratio >= dashboard_data.FULL_RATIO:
        return RED
    if ratio >= dashboard_data.WARN_RATIO:
        return AMBER
    return ACCENT


def step_title(key):
    return {'quick': t('nav.quick'), 'projects': t('nav.projects'), 'ai': t('nav.ai'), 'games': t('nav.games')}[key]


def ago(timestamp, now=None):
    seconds = max(0, (now or time.time()) - timestamp)
    if seconds < 60:
        return t('dash.ago_now')
    if seconds < 3600:
        return t('dash.ago_minutes', n=int(seconds // 60))
    if seconds < 86400:
        return t('dash.ago_hours', n=int(seconds // 3600))
    return t('dash.ago_days', n=int(seconds // 86400))


def suggestion_text(code, values):
    shown = {key: pretty(value) if key == 'size' else value for key, value in values.items()}
    if code == 'full_drive':
        return t('dash.tip.full_drive', **shown)
    if code == 'safe_cache':
        return t('dash.tip.safe_cache', **shown)
    if code == 'stale_projects':
        return t('dash.tip.stale_projects', **shown)
    if code == 'ai_duplicates':
        return t('dash.tip.ai_duplicates', **shown)
    if code == 'games_full_drive':
        return t('dash.tip.games_full_drive', **shown)
    if code == 'need_scan':
        return t('dash.tip.need_scan')
    return t('dash.tip.need_compare')


def rounded_bar(canvas, x0, y0, x1, y1, ratio, color):
    """A pill-shaped track with a filled part; both ends are round."""
    radius = (y1 - y0) / 2

    def pill(right, fill):
        right = max(right, x0 + 2 * radius)
        canvas.create_oval(x0, y0, x0 + 2 * radius, y1, fill=fill, outline='')
        canvas.create_oval(right - 2 * radius, y0, right, y1, fill=fill, outline='')
        canvas.create_rectangle(x0 + radius, y0, right - radius, y1, fill=fill, outline='')

    pill(x1, TRACK)
    if ratio > 0:
        pill(x0 + (x1 - x0) * min(1.0, ratio), color)


class Dashboard(Page):
    def __init__(self, parent, app):
        super().__init__(parent, app, t('dash.title'), t('dash.subtitle'))
        self.refresh_queue = []
        self.refresh_step = None
        self.refresh_started = False
        self.step_ran = False
        self.step_states = {}
        self.trend_key = None
        self.trend_result = None
        self.layout = None
        self.slots = {}
        self.specs = {}
        self.relayout_job = None
        self.unsized = False
        self.strip_job = None
        self.drive_rows = []
        self.font = ui_font()
        self.fonts = {}

        self.refresh_button = ttk.Button(self.actions, text=t('dash.btn_refresh_all'), style='Primary.TButton',
                                         command=self.start_refresh)
        self.refresh_button.pack(side='right')
        self.stop_button = ttk.Button(self.actions, text=t('btn.stop'), command=self.stop_refresh)
        self.stop_button.pack(side='right', padx=6)
        self.stop_button.state(['disabled'])
        ttk.Label(self.frame, textvariable=self.status, foreground=MUTED).pack(side='bottom', fill='x', pady=(6, 0))

        self.strip = tk.Frame(self.frame, bg=BG)
        self.chips = {}
        for key in REFRESH_STEPS:
            chip = tk.Label(self.strip, bg=BG, font=self.f(9), padx=self.px(10), pady=self.px(3))
            chip.pack(side='left', padx=(0, self.px(6)))
            self.chips[key] = chip

        self.box = tk.Frame(self.frame, bg=BG)
        self.box.pack(fill='both', expand=True)
        self.canvas = tk.Canvas(self.box, bg=BG, bd=0, highlightthickness=0, yscrollincrement=self.px(30))
        self.scrollbar = ttk.Scrollbar(self.box, orient='vertical', command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.canvas.grid(row=0, column=0, sticky='nsew')
        self.box.rowconfigure(0, weight=1)
        self.box.columnconfigure(0, weight=1)
        # The scrollbar keeps its place even while hidden, so showing it never changes the content width.
        self.box.columnconfigure(1, minsize=self.scrollbar.winfo_reqwidth())
        self.body = tk.Frame(self.canvas, bg=BG)
        self.body.bind('<Configure>', lambda _: self.update_scrollbar())
        self.body_window = self.canvas.create_window(0, 0, window=self.body, anchor='nw')
        self.canvas.bind('<Configure>', self.resize)
        self.canvas.bind('<MouseWheel>', self.scroll)

    # ---- page lifecycle ----

    @property
    def busy(self):
        # A running "refresh all" blocks language changes and elevation between its steps too.
        return self.refresh_step is not None or super().busy

    def ensure(self):
        """Read the saved results when the page is shown. Nothing here scans or measures."""
        self.update()
        if self.refresh_step is None and not any((devpages.DATA / f'{name}.json').exists()
                                                  for name in dashboard_data.CACHE_NAMES):
            self.status.set(t('dash.first_run'))

    # ---- refresh all ----

    def start_refresh(self):
        if self.refresh_step is not None or self.app.closing:
            return
        if self.app.job or self.app.cleanup_active or any(page.busy for page in self.app.pages.values()):
            self.status.set(t('dash.refresh_busy'))
            return
        self.cancel.clear()
        self.refresh_queue = list(REFRESH_STEPS)
        self.step_states = {key: 'wait' for key in REFRESH_STEPS}
        self.refresh_button.state(['disabled'])
        self.stop_button.state(['!disabled'])
        self.show_strip()
        self.next_step()

    def stop_refresh(self):
        if self.refresh_step is None:
            return
        self.cancel.set()
        page = self.app.pages.get(self.refresh_step)
        if page is not None and not page.cleanup_running:
            page.cancel.set()
        self.stop_button.state(['disabled'])
        self.status.set(t('status.stopping'))

    def next_step(self):
        if not self.refresh_queue or self.cancel.is_set() or self.app.closing:
            self.end_refresh()
            return
        self.refresh_step = self.refresh_queue.pop(0)
        self.refresh_started = self.step_ran = False
        self.step_states[self.refresh_step] = 'run'
        self.paint_strip()
        number = len(REFRESH_STEPS) - len(self.refresh_queue)
        self.status.set(t('dash.refreshing', current=number, total=len(REFRESH_STEPS),
                          name=step_title(self.refresh_step)))
        self.app.page_for(self.refresh_step)
        self.update()
        self.root.after(STEP_MS, self.watch_step)

    def watch_step(self):
        if not self.frame.winfo_exists():
            return
        if self.app.closing:
            self.end_refresh()
            return
        page = self.app.pages.get(self.refresh_step)
        if page is None:
            self.end_refresh()
            return
        # Wait for the worker and for the page to handle its last events (that is when it saves).
        if page.busy or not page.events.empty():
            self.root.after(STEP_MS, self.watch_step)
            return
        if not self.refresh_started and not self.cancel.is_set():
            self.refresh_started = True
            if self.run_step(self.refresh_step, page):
                self.step_ran = True
                self.root.after(STEP_MS, self.watch_step)
                return
        self.step_states[self.refresh_step] = 'done' if self.step_ran and not self.cancel.is_set() else 'skip'
        self.paint_strip()
        self.next_step()

    def run_step(self, key, page):
        if self.app.cleanup_active:
            return False
        if key == 'quick':
            page.measure()
        elif key == 'projects':
            if not any(os.path.isdir(path) for path in page.roots):
                return False  # start() would open a dialog; there is simply nothing to search.
            page.start()
        else:
            page.loaded = True
            page.start()
        return page.busy

    def end_refresh(self):
        running = self.refresh_step is not None
        self.refresh_queue = []
        self.refresh_step = None
        self.refresh_button.state(['!disabled'])
        self.stop_button.state(['disabled'])
        if running and not self.app.closing:
            self.status.set(t('dash.refresh_stopped') if self.cancel.is_set()
                            else t('dash.refresh_done', when=stamp(time.time())))
            self.paint_strip()
            self.strip_job = self.root.after(4000, self.hide_strip)
            self.update()

    def show_strip(self):
        if self.strip_job is not None:
            self.root.after_cancel(self.strip_job)
            self.strip_job = None
        if not self.strip.winfo_manager():
            self.strip.pack(fill='x', pady=(0, self.px(8)), before=self.box)
        self.paint_strip()

    def hide_strip(self):
        self.strip_job = None
        if self.refresh_step is None and self.strip.winfo_exists():
            self.strip.pack_forget()

    def paint_strip(self):
        for key, chip in self.chips.items():
            symbol, background, color = CHIPS[self.step_states.get(key, 'wait')]
            chip.configure(text=f'{symbol}  {step_title(key)}', bg=background, fg=color)

    # ---- data ----

    def stale_days(self):
        try:
            return max(0, int(load_settings().get('stale_days', 30)))
        except (TypeError, ValueError, AttributeError):
            return 30

    def scan_state(self):
        app = self.app
        if app.db is None or not app.scan_date:
            return None
        return {'time': app.scan_date / 1e9, 'count': app.count, 'total': app.total, 'partial': app.partial}

    def drives(self):
        return dashboard_data.drive_summary([path for path, fixed in self.app.drive_list if fixed], shutil.disk_usage)

    def load_trend(self):
        scan_date = None if self.app.partial or self.app.db is None else self.app.scan_date
        files = dashboard_data.trend_files(self.app.index_directory, scan_date)
        key = tuple(str(path) for _, path in files)
        if key != self.trend_key:
            self.trend_key = key
            self.trend_result = dashboard_data.trend(files) if len(files) >= 2 else None

    def busy_steps(self):
        found = {key for key in REFRESH_STEPS if getattr(self.app.pages.get(key), 'busy', False)}
        if self.refresh_step is not None:
            found.add(self.refresh_step)
        return found

    def freshness(self, section):
        text = ago(section['time'])
        if section['partial']:
            text = t('dash.partial', detail=text)
        if time.time() - section['time'] > STALE_DAYS * 86400:
            return t('dash.stale', detail=text), AMBER
        return text, MUTED

    def update(self):
        """Called when the page is shown or some work finishes; there is no timer."""
        if not self.frame.winfo_exists():
            return
        if self.canvas.winfo_width() <= 1:
            self.frame.update_idletasks()
        if self.canvas.winfo_width() <= 1:
            # The window is not on screen yet: building now would guess the width and be rebuilt moments
            # later. resize() calls back here as soon as the real width is known.
            self.unsized = True
            return
        self.unsized = False
        self.load_trend()
        days = self.stale_days()
        summary = dashboard_data.summarize(devpages.DATA, days)
        drives = self.drives()
        scan = self.scan_state()
        duplicates = self.app.dupe_summary[2] if scan and self.app.dupe_summary else None
        busy = self.busy_steps()
        welcome = (scan is None and not busy and summary['cleanup'] is None
                   and all(summary[key] is None for key in ('quick', 'projects', 'ai', 'games')))
        layout = (welcome, max(self.canvas.winfo_width(), self.px(600)) >= self.px(WIDE))
        if layout != self.layout:
            self.build_layout(layout)
        self.set_drives(drives)
        if welcome:
            self.place('welcome', ('welcome',), self.build_welcome)
            return
        self.place('kpis', self.kpi_spec(summary, scan, duplicates, days, busy), self.build_kpis)
        self.place('usage', self.usage_spec(summary, busy), self.build_usage)
        self.place('tips', tuple((code, page, suggestion_text(code, values)) for code, page, values in
                                 dashboard_data.suggestions(summary, drives, scan, duplicates)), self.build_tips)
        self.place('trend', self.trend_spec(), self.build_trend)
        self.place('activity', self.activity_spec(summary['cleanup'], scan), self.build_activity)

    def place(self, name, spec, builder):
        """Rebuild one section, and only when what it would show is different."""
        slot = self.slots.get(name)
        if slot is None or self.specs.get(name) == spec:
            return
        self.specs[name] = spec
        for child in slot.winfo_children():
            child.destroy()
        builder(slot, spec)
        self.bind_wheel(slot)

    def kpi_spec(self, summary, scan, duplicates, days, busy):
        quick, projects = summary['quick'], summary['projects']
        tiles = []
        for title, color, section, key, page in ((t('dash.metric_safe'), GREEN, quick, 'safe', 'quick'),
                                                 (t('dash.metric_cost'), AMBER, quick, 'cost', 'quick'),
                                                 (t('dash.metric_stale', days=days), BLUE, projects, 'stale',
                                                  'projects')):
            value = pretty(section[key]) if section else '—'
            if page in busy:
                caption, tone = t('label.calculating'), ACCENT
            elif section:
                caption, tone = self.freshness(section)
            else:
                caption, tone = t('dash.not_measured'), MUTED
            tiles.append((title, color, value, caption, tone, page))
        if scan is None:
            tiles.append((t('dash.metric_dupes'), GRAY, '—', t('dash.no_scan'), MUTED, 'overview'))
        elif duplicates is None:
            tiles.append((t('dash.metric_dupes'), GRAY, '—', t('dash.dupes_none'), MUTED, 'dupes'))
        else:
            tiles.append((t('dash.metric_dupes'), GRAY, pretty(duplicates), ago(scan['time']), MUTED, 'dupes'))
        return tuple(tiles)

    def usage_spec(self, summary, busy):
        rows = []
        for key, title, color in (('games', t('dash.usage_games'), AMBER), ('ai', t('dash.usage_ai'), ACCENT),
                                  ('projects', t('dash.usage_projects'), BLUE)):
            section = summary[key]
            if key in busy:
                caption, tone = t('label.calculating'), ACCENT
            elif section:
                caption, tone = self.freshness(section)
            else:
                caption, tone = t('dash.not_measured'), MUTED
            rows.append((key, title, color, section['total'] if section else None, caption, tone))
        return tuple(rows)

    def trend_spec(self):
        result = self.trend_result
        if result is None or len(result['points']) < 2:
            return None
        return tuple(result['points']), tuple(result['growth']), result['since']

    def activity_spec(self, cleanup, scan):
        if cleanup:
            first = t('dash.last_cleanup', when=ago(cleanup['time']), size=pretty(cleanup['bytes']),
                      done=cleanup['completed'], total=cleanup['total'])
        else:
            first = t('dash.no_cleanup')
        if scan:
            second = t('dash.last_scan', when=ago(scan['time']), count=f"{scan['count']:,}", size=pretty(scan['total']))
            if scan['partial']:
                second = t('dash.partial', detail=second)
        else:
            second = t('dash.no_scan')
        return first, second

    # ---- layout ----

    def resize(self, event):
        self.canvas.itemconfigure(self.body_window, width=event.width)
        if self.unsized and event.width > 1:
            self.update()
            return
        # Canvases follow the width by themselves; only switching between one and two columns rebuilds.
        if self.layout is not None and (event.width >= self.px(WIDE)) != self.layout[1]:
            if self.relayout_job is not None:
                self.root.after_cancel(self.relayout_job)
            self.relayout_job = self.root.after(120, self.relayout)
        self.update_scrollbar()

    def settle(self):
        """Run a pending one/two-column switch now instead of after its resize delay."""
        if self.relayout_job is not None:
            self.root.after_cancel(self.relayout_job)
            self.relayout()

    def relayout(self):
        self.relayout_job = None
        self.layout = None
        self.update()

    def build_layout(self, layout):
        welcome, wide = layout
        self.layout = layout
        self.specs.clear()
        for child in self.body.winfo_children():
            child.destroy()
        self.slots = {}
        gap = self.px(GAP)

        def slot(parent, name):
            frame = tk.Frame(parent, bg=BG)
            frame.pack(fill='x', pady=(0, gap))
            self.slots[name] = frame

        self.build_hero(self.body)
        if welcome:
            slot(self.body, 'welcome')
        else:
            slot(self.body, 'kpis')
            if wide:
                main = tk.Frame(self.body, bg=BG)
                main.pack(fill='x')
                main.columnconfigure(0, weight=3, uniform='main')
                main.columnconfigure(1, weight=2, uniform='main')
                left, right = tk.Frame(main, bg=BG), tk.Frame(main, bg=BG)
                left.grid(row=0, column=0, sticky='nsew', padx=(0, gap // 2))
                right.grid(row=0, column=1, sticky='nsew', padx=(gap - gap // 2, 0))
                for name, parent in (('usage', left), ('trend', left), ('tips', right), ('activity', right)):
                    slot(parent, name)
            else:
                for name in ('usage', 'tips', 'trend', 'activity'):
                    slot(self.body, name)
        self.bind_wheel(self.body)

    def update_scrollbar(self):
        self.canvas.configure(scrollregion=self.canvas.bbox(self.body_window))
        if self.body.winfo_reqheight() > self.canvas.winfo_height():
            self.scrollbar.grid(row=0, column=1, sticky='ns')
        else:
            self.scrollbar.grid_remove()
            self.canvas.yview_moveto(0)

    def scroll(self, event):
        if self.scrollbar.winfo_ismapped():
            self.canvas.yview_scroll(-int(event.delta / 120), 'units')

    def bind_wheel(self, widget):
        widget.bind('<MouseWheel>', self.scroll, add='+')
        for child in widget.winfo_children():
            self.bind_wheel(child)

    # ---- building blocks ----
    # Tk is slow to create and destroy widgets on some PCs (over 10 ms each), so text-heavy parts are
    # drawn as canvas items: they cost almost nothing and simply redraw when the width changes.

    def f(self, size, bold=False):
        """Fonts are kept for the life of the page so Tk does not load them again on every rebuild."""
        key = (size, bool(bold))
        if key not in self.fonts:
            self.fonts[key] = tkfont.Font(root=self.root, family=self.font, size=size,
                                          weight='bold' if bold else 'normal')
        return self.fonts[key]

    def card(self, parent, accent=None):
        outer = tk.Frame(parent, bg=PANEL, highlightbackground=LINE, highlightcolor=LINE, highlightthickness=1)
        outer.pack(fill='both', expand=True)
        if accent:
            tk.Frame(outer, bg=accent, height=self.px(3)).pack(fill='x')
        inner = tk.Frame(outer, bg=PANEL, padx=self.px(PAD), pady=self.px(12))
        inner.pack(fill='both', expand=True)
        return outer, inner

    def header(self, parent, title, *, link=None):
        row = tk.Frame(parent, bg=PANEL)
        row.pack(fill='x', pady=(0, self.px(6)))
        tk.Label(row, text=title, bg=PANEL, fg=INK, font=self.f(10, True)).pack(side='left')
        if link:
            text, page = link
            target = tk.Label(row, text=f'{text}  ›', bg=PANEL, fg=ACCENT, cursor='hand2', font=self.f(9))
            target.pack(side='right')
            target.bind('<Button-1>', lambda _: self.app.show(page))
        return row

    def drawing(self, parent, draw, background=PANEL, **pack):
        """A canvas that sizes its height to what draw(canvas, width) returns, redrawn when the width changes."""
        canvas = tk.Canvas(parent, bg=background, height=1, bd=0, highlightthickness=0)
        canvas.pack(fill='x', **pack)
        drawn = {'width': None}

        def redraw(_=None):
            width = canvas.winfo_width()
            if width <= 1 or width == drawn['width']:
                return
            drawn['width'] = width
            canvas.delete('all')
            canvas.configure(height=max(1, int(draw(canvas, width))))

        canvas.bind('<Configure>', redraw)
        return canvas

    def text(self, canvas, x, y, value, *, size=9, bold=False, color=INK, anchor='nw', width=0):
        """Draw text that never takes mouse events, so hovering it keeps the row underneath highlighted."""
        return canvas.create_text(x, y, text=value, anchor=anchor, fill=color, font=self.f(size, bold),
                                  width=max(0, int(width)), state='disabled')

    def bottom(self, canvas, item):
        box = canvas.bbox(item)
        return box[3] if box else 0

    def hotspot(self, canvas, item, page, *, outline=False):
        """Make one background item open a page, with a hover state instead of a separate button."""
        def paint(on):
            canvas.itemconfigure(item, fill=HOVER if on else PANEL)
            if outline:
                canvas.itemconfigure(item, outline=ACCENT if on else LINE)
            canvas.configure(cursor='hand2' if on else '')

        canvas.tag_bind(item, '<Enter>', lambda _: paint(True))
        canvas.tag_bind(item, '<Leave>', lambda _: paint(False))
        canvas.tag_bind(item, '<Button-1>', lambda _: self.app.show(page))

    def ellipsize(self, value, size, limit):
        font = self.f(size)
        if font.measure(value) <= limit:
            return value
        keep = len(value)
        while keep > 4 and font.measure(value[:keep // 2] + '…' + value[-(keep - keep // 2):]) > limit:
            keep -= 2
        return value[:keep // 2] + '…' + value[-(keep - keep // 2):]

    # ---- sections ----

    def build_hero(self, parent):
        holder = tk.Frame(parent, bg=BG)
        holder.pack(fill='x', pady=(0, self.px(GAP)))
        _, inner = self.card(holder)
        row = self.header(inner, t('dash.drives_title'))
        self.pill = tk.Label(row, bg=PANEL, font=self.f(9, True), padx=self.px(10), pady=self.px(1))
        self.pill.pack(side='right')
        self.hero_canvas = tk.Canvas(inner, bg=PANEL, height=self.px(DRIVE_ROW), bd=0, highlightthickness=0)
        self.hero_canvas.pack(fill='x')
        self.hero_canvas.bind('<Configure>', lambda _: self.draw_drives())
        self.drive_rows = None

    def set_drives(self, drives):
        rows = tuple((d['root'], d['ratio'], d['free'], d['total']) for d in drives)
        if rows == self.drive_rows:
            return
        self.drive_rows = rows
        worst = max(drives, key=lambda d: d['ratio'], default=None)
        if worst is None:
            self.pill.configure(text='', bg=PANEL)
        else:
            if worst['ratio'] >= dashboard_data.FULL_RATIO:
                level, text = 'full', t('dash.health_full', drive=worst['root'])
            elif worst['ratio'] >= dashboard_data.WARN_RATIO:
                level, text = 'warn', t('dash.health_warn', drive=worst['root'])
            else:
                level, text = 'ok', t('dash.health_ok')
            background, color = PILLS[level]
            self.pill.configure(text=text, bg=background, fg=color)
        self.hero_canvas.configure(height=self.px(DRIVE_ROW) * max(1, len(rows)))
        self.draw_drives()

    def draw_drives(self):
        canvas = self.hero_canvas
        canvas.delete('all')
        width = canvas.winfo_width()
        if width <= 1 or not self.drive_rows:
            return
        row_height = self.px(DRIVE_ROW)
        lines = [t('dash.drive_line', pct=round(ratio * 100), free=pretty(free), total=pretty(total))
                 for _, ratio, free, total in self.drive_rows]
        text_width = min(max(self.f(9).measure(line) for line in lines), width * 0.5)
        for index, (root, ratio, _, _) in enumerate(self.drive_rows):
            middle = index * row_height + row_height / 2
            full = ratio >= dashboard_data.FULL_RATIO
            self.text(canvas, 0, middle, root, size=11, bold=True, color=RED if full else INK, anchor='w')
            rounded_bar(canvas, self.px(70), middle - self.px(5), width - text_width - self.px(20),
                        middle + self.px(5), ratio, usage_color(ratio))
            self.text(canvas, width, middle, lines[index], color=RED if full else MUTED, anchor='e')

    def build_welcome(self, slot, _spec):
        _, inner = self.card(slot, ACCENT)

        def draw(canvas, width):
            y = self.bottom(canvas, self.text(canvas, 0, 0, t('dash.welcome_title'), size=15, bold=True))
            y = self.bottom(canvas, self.text(canvas, 0, y + self.px(6), t('dash.welcome_body'), color=MUTED,
                                              width=width)) + self.px(12)
            size = self.px(26)
            for number, key in enumerate(('dash.welcome_step1', 'dash.welcome_step2', 'dash.welcome_step3'), 1):
                canvas.create_oval(0, y, size, y + size, fill=SOFT, outline='')
                self.text(canvas, size / 2, y + size / 2, str(number), size=10, bold=True, color=ACCENT,
                          anchor='center')
                item = self.text(canvas, size + self.px(12), y + size / 2, t(key), size=10, anchor='w',
                                 width=width - size - self.px(12))
                y = max(y + size, self.bottom(canvas, item)) + self.px(8)
            return y

        self.drawing(inner, draw)
        ttk.Button(inner, text=t('dash.btn_refresh_all'), style='Primary.TButton',
                   command=self.start_refresh).pack(anchor='w', pady=(self.px(8), 0))

    def build_kpis(self, slot, tiles):
        columns = 4 if self.layout[1] else 2

        def draw(canvas, width):
            gap, pad = self.px(GAP), self.px(PAD)
            tile_width = (width - gap * (columns - 1)) / columns
            top = 0
            for start in range(0, len(tiles), columns):
                boxes, bottom = [], top
                for column, (title, color, value, caption, tone, page) in enumerate(tiles[start:start + columns]):
                    x0 = column * (tile_width + gap)
                    x1 = x0 + tile_width
                    box = canvas.create_rectangle(x0, top, x1 - 1, top + 1, fill=PANEL, outline=LINE)
                    canvas.create_rectangle(x0, top, x1, top + self.px(3), fill=color, outline='', state='disabled')
                    self.text(canvas, x1 - pad, top + self.px(13), '›', size=13, color=MUTED, anchor='ne')
                    y = self.bottom(canvas, self.text(canvas, x0 + pad, top + self.px(18), title, color=MUTED,
                                                      width=tile_width - 2 * pad - self.px(14)))
                    y = self.bottom(canvas, self.text(canvas, x0 + pad, y + self.px(4), value, size=20, bold=True,
                                                      color=INK if value != '—' else GRAY))
                    y = self.bottom(canvas, self.text(canvas, x0 + pad, y + self.px(2), caption, size=8, color=tone,
                                                      width=tile_width - 2 * pad))
                    boxes.append((box, x0, x1))
                    bottom = max(bottom, y + self.px(14))
                    self.hotspot(canvas, box, page, outline=True)
                for box, x0, x1 in boxes:  # tiles in one row share the tallest height
                    canvas.coords(box, x0, top, x1 - 1, bottom - 1)
                    canvas.tag_lower(box)
                top = bottom + gap
            return top - gap

        self.drawing(slot, draw, background=BG)

    def build_usage(self, slot, rows):
        _, inner = self.card(slot)
        self.header(inner, t('dash.usage_title'))
        largest = max((row[3] for row in rows if row[3]), default=0)

        def draw(canvas, width):
            top = self.bottom(canvas, self.text(canvas, 0, 0, t('dash.usage_note'), size=8, color=MUTED,
                                                width=width)) + self.px(8)
            row_height = self.px(USAGE_ROW)
            for page, title, color, total, caption, tone in rows:
                box = canvas.create_rectangle(-self.px(6), top - self.px(4), width + self.px(6),
                                              top + row_height - self.px(6), fill=PANEL, outline='')
                self.text(canvas, 0, top + self.px(8), title, size=10, bold=True, anchor='w')
                self.text(canvas, self.f(10, True).measure(title) + self.px(10), top + self.px(9), caption, size=8,
                          color=tone, anchor='w')
                self.text(canvas, width, top + self.px(8), pretty(total) if total is not None else '—', size=10,
                          bold=True, color=INK if total is not None else GRAY, anchor='e')
                rounded_bar(canvas, 0, top + self.px(21), width, top + self.px(29),
                            total / largest if total and largest else 0, color)
                for item in canvas.find_overlapping(0, top + self.px(20), width, top + self.px(30)):
                    if item != box:
                        canvas.itemconfigure(item, state='disabled')
                self.hotspot(canvas, box, page)
                top += row_height
            return top - self.px(6)

        self.drawing(inner, draw)

    def build_tips(self, slot, tips):
        _, inner = self.card(slot)
        self.header(inner, t('dash.tips_title'))

        def draw(canvas, width):
            if not tips:
                return self.bottom(canvas, self.text(canvas, 0, 0, f"✓  {t('dash.tips_none')}", color=GREEN,
                                                     width=width))
            y = 0
            for index, (code, page, value) in enumerate(tips):
                if index:
                    canvas.create_line(0, y, width, y, fill=LINE, state='disabled')
                box = canvas.create_rectangle(-self.px(6), y + 1, width + self.px(6), y + 2, fill=PANEL, outline='')
                item = self.text(canvas, self.px(14), y + self.px(11), value, size=10,
                                 width=width - self.px(36))
                end = self.bottom(canvas, item) + self.px(11)
                canvas.coords(box, -self.px(6), y + 1, width + self.px(6), end)
                canvas.create_rectangle(0, y + self.px(9), self.px(3), end - self.px(9),
                                        fill=TIP_COLORS.get(code, ACCENT), outline='', state='disabled')
                self.text(canvas, width, (y + end) / 2, '›', size=13, color=MUTED, anchor='e')
                self.hotspot(canvas, box, page)
                y = end
            return y

        self.drawing(inner, draw)

    def build_trend(self, slot, spec):
        _, inner = self.card(slot)
        self.header(inner, t('dash.trend_title'), link=(t('dash.btn_growth'), 'growth'))
        if spec is None:
            self.drawing(inner, lambda canvas, width: self.bottom(
                canvas, self.text(canvas, 0, 0, t('dash.trend_need'), color=MUTED, width=width)))
            return
        points, growth, since = spec
        change = points[-1][1] - points[0][1]
        days = max(1, round((points[-1][0] - points[0][0]) / 1e9 / 86400))
        sign = '+' if change >= 0 else '−'

        def draw(canvas, width):
            item = self.text(canvas, 0, 0, pretty(points[-1][1]), size=18, bold=True)
            right = canvas.bbox(item)[2]
            self.text(canvas, right + self.px(10), self.bottom(canvas, item) - self.px(8),
                      t('dash.trend_delta', days=days, change=f'{sign}{pretty(abs(change))}'), bold=True,
                      color=AMBER if change > 0 else GREEN, anchor='sw')
            top = self.bottom(canvas, item) + self.px(6)
            self.draw_trend(canvas, points, top, width, self.px(96))
            y = top + self.px(96) + self.px(10)
            when = datetime.fromtimestamp(since / 1e9).strftime('%m/%d')
            y = self.bottom(canvas, self.text(canvas, 0, y, t('dash.trend_growth', when=when), size=8,
                                              color=MUTED, width=width)) + self.px(4)
            if not growth:
                return self.bottom(canvas, self.text(canvas, 0, y, t('dash.trend_no_growth')))
            amount = self.px(96)
            for folder, delta in growth[:GROWTH_ROWS]:
                self.text(canvas, amount, y, f'+{pretty(delta)}', bold=True, color=AMBER, anchor='ne')
                self.text(canvas, amount + self.px(12), y, self.ellipsize(folder, 9, width - amount - self.px(12)))
                y += self.px(22)
            return y

        self.drawing(inner, draw)

    def draw_trend(self, canvas, points, top_edge, width, height):
        left, right, top, bottom = self.px(6), self.px(70), top_edge + self.px(10), top_edge + height - self.px(22)
        times, values = [p[0] for p in points], [p[1] for p in points]
        span = (times[-1] - times[0]) or 1
        low, high = min(values), max(values)
        margin = (high - low) * 0.35 or high * 0.05 or 1
        low, high = low - margin, high + margin * 0.6
        xs = [left + (moment - times[0]) / span * (width - left - right) for moment in times]
        ys = [top + (1 - (value - low) / (high - low)) * (bottom - top) for value in values]
        for fraction in (0, 0.5, 1):
            y = top + fraction * (bottom - top)
            canvas.create_line(left, y, width - right, y, fill=GRID)
        canvas.create_polygon(xs[0], bottom, *[c for xy in zip(xs, ys) for c in xy], xs[-1], bottom,
                              fill=SOFT, outline='')
        canvas.create_line(*[c for xy in zip(xs, ys) for c in xy], fill=ACCENT, width=self.px(2))
        radius = self.px(4)
        for index, (x, y) in enumerate(zip(xs, ys)):
            last = index == len(xs) - 1
            canvas.create_oval(x - radius, y - radius, x + radius, y + radius, width=self.px(2), outline=ACCENT,
                               fill=ACCENT if last else PANEL)
            anchor = 'nw' if index == 0 else 'ne' if last else 'n'
            self.text(canvas, x, bottom + self.px(5), datetime.fromtimestamp(times[index] / 1e9).strftime('%m/%d'),
                      size=8, color=MUTED, anchor=anchor)
        self.text(canvas, xs[-1] + self.px(10), ys[-1], pretty(values[-1]), bold=True, anchor='w')

    def build_activity(self, slot, lines):
        _, inner = self.card(slot)
        self.header(inner, t('dash.activity_title'))

        def draw(canvas, width):
            y = 0
            for value in lines:
                radius = self.px(3)
                canvas.create_oval(0, y + self.px(7) - radius, 2 * radius, y + self.px(7) + radius, fill=GRAY,
                                   outline='')
                y = self.bottom(canvas, self.text(canvas, self.px(16), y, value, color=MUTED,
                                                  width=width - self.px(16))) + self.px(6)
            return y - self.px(6)

        self.drawing(inner, draw)
