"""TaroKit Disk Inspector desktop UI for Windows 10 and 11."""

import csv
import json
import math
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import i18n
import modelmap
from i18n import t

import aimodels
import aipage
import charts
import cleaners
import comfy
import comfyclean
import dashboard
import devpages
import engine
import gamespage
import memory
import native_scanner
import updates
import verdict
import windows


BG, PANEL, LINE = '#f7f5f9', '#ffffff', '#ded8e5'
NAV, NAV_HOVER, ACCENT = '#302639', '#493955', '#694b88'
INK, MUTED, PALE = '#30263b', '#685e72', '#efe8f6'
BODY, TITLE = 9, 14  # points: 9 pt is 12 px at 100% scaling
VERSION = '0.3.3'
DATA_DIR = devpages.DATA
TAROKIT_URL = 'https://tarokit.com/'
KOFI_URL = 'https://ko-fi.com/M4H82A8SOS'
BRAND_ASSETS = i18n.resource_path('assets')
PAGE = 250
PAGE_KEYS = {'dashboard', 'quick', 'projects', 'ai', 'games', 'settings', 'about'}
VIZ_MODES = {'types', 'age', 'models', 'large', 'dupes', 'downloads', 'old', 'all', 'growth', 'plan'}
VERDICT_COLORS = {verdict.GREEN: ('#14532d', '#e8f7ee'), verdict.AMBER: ('#7c4a03', '#fff5e3'),
                  verdict.RED: ('#8b1d1d', '#fdeceb')}
# ComfyUI reference status -> verdict colour: unused models are the deletion candidates.
MODEL_COLORS = {
    comfy.STATUS_UNUSED: verdict.GREEN,
    comfy.STATUS_AMBIGUOUS: verdict.AMBER,
    comfy.STATUS_NO_WORKFLOWS: verdict.AMBER,
    comfy.STATUS_DIRECT: verdict.RED,
    comfy.STATUS_MISSING: verdict.AMBER,
}


def ui_font():
    return i18n.ui_font()


def app_title():
    return t('app.title')


def app_tagline():
    return t('app.tagline')


def modes():
    return {
        'overview': (t('mode.overview.title'), t('mode.overview.subtitle')),
        'growth': (t('mode.growth.title'), t('mode.growth.subtitle')),
        'plan': (t('mode.plan.title'), t('mode.plan.subtitle')),
        'large': (t('mode.large.title'), t('mode.large.subtitle')),
        'models': (t('mode.models.title'), t('mode.models.subtitle')),
        'dupes': (t('mode.dupes.title'), t('mode.dupes.subtitle')),
        'types': (t('mode.types.title'), t('mode.types.subtitle')),
        'age': (t('mode.age.title'), t('mode.age.subtitle')),
        'old': (t('mode.old.title'), t('mode.old.subtitle')),
        'downloads': (t('mode.downloads.title'), t('mode.downloads.subtitle')),
        'all': (t('mode.all.title'), t('mode.all.subtitle')),
        'issues': (t('mode.issues.title'), t('mode.issues.subtitle')),
    }


def page_titles():
    return {
        'dashboard': t('nav.dashboard'),
        'quick': t('nav.quick'),
        'projects': t('nav.projects'),
        'ai': t('nav.ai'),
        'games': t('nav.games'),
        'settings': t('nav.settings'),
        'about': t('nav.about'),
    }


def navigation():
    return (
        (None, ('dashboard',)),
        (t('nav.section.clean'), ('quick', 'projects', 'ai', 'models', 'games')),
        (t('nav.section.analyze'), ('overview', 'large', 'dupes', 'downloads', 'old', 'types', 'age', 'growth', 'plan', 'all', 'issues')),
    )


def verdict_filter_options():
    return (
        ('all', t('filter.all')),
        (verdict.GREEN, t('filter.only_green')),
        (verdict.AMBER, t('filter.only_amber')),
        (verdict.RED, t('filter.only_red')),
    )


def model_filter_options():
    return (
        ('all', t('filter.models_all')),
        (comfy.STATUS_DIRECT, t('comfy.status.direct')),
        (comfy.STATUS_AMBIGUOUS, t('comfy.status.ambiguous')),
        (comfy.STATUS_UNUSED, t('comfy.status.unused')),
        (comfy.STATUS_MISSING, t('comfy.status.missing')),
        (comfy.STATUS_NO_WORKFLOWS, t('comfy.status.no_workflows')),
    )


def model_group_options():
    return (('kind', t('kind.by_kind')), ('family', t('kind.by_family')), ('status', t('kind.by_status')))


def file_columns():
    return [
        ('name', t('col.name'), 240), ('size', t('col.size'), 88), ('what', t('col.what'), 250),
        ('advice', t('col.advice'), 92), ('mtime', t('col.mtime'), 96), ('folder', t('col.folder'), 330),
    ]


def age_labels():
    return (t('age.lt_30'), t('age.30_89'), t('age.90_364'), t('age.gte_365'))


def scope_all():
    return t('scope.all_fixed')


def scope_custom():
    return t('scope.custom_folder')


def language_options():
    return [('auto', t('lang.auto')), *i18n.SUPPORTED_LOCALES]


def kind_search_sql(search):
    matched = [c for c in verdict.TYPE_CODES if search in c or search in verdict.type_label(c).lower()]
    if matched:
        placeholders = ','.join('?' for _ in matched)
        return f'(instr(lower(kind), ?) > 0 OR kind IN ({placeholders}))', [search, *matched]
    return 'instr(lower(kind), ?) > 0', [search]


def is_drive_root(path):
    if not path:
        return False
    drive, tail = os.path.splitdrive(path)
    return bool(drive) and tail in ('\\', '/', '')


def usage_bar(ratio, width=10):
    ratio = max(0.0, min(1.0, ratio))
    filled = round(ratio * width)
    return f"{'█' * filled}{'░' * (width - filled)}  {ratio * 100:5.1f}%"


def usage_color(ratio):
    if ratio >= 0.90:
        return '#c83737'
    if ratio >= 0.75:
        return '#c97a16'
    return ACCENT


def pretty(size):
    amount = float(size)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if amount < 1024 or unit == 'TB':
            return f'{amount:,.0f} {unit}' if unit == 'B' else f'{amount:,.2f} {unit}'
        amount /= 1024


clock = devpages.clock


def previous_scan_seconds(meta, scope, fast):
    """How long the last complete scan of the same scope and method took, if it was recorded."""
    if not meta or meta.get('partial') or meta.get('scope') != scope or meta.get('fast') != fast:
        return None
    elapsed = meta.get('elapsed')
    return elapsed if type(elapsed) in (int, float) and elapsed > 0 else None


def date(value):
    try:
        return datetime.fromtimestamp(value / 1_000_000_000).strftime('%Y-%m-%d')
    except (ValueError, OSError, OverflowError):
        return str(value)


def button(parent, title, action, primary=False):
    return ttk.Button(parent, text=title, command=action, style='Primary.TButton' if primary else 'TButton')


def px(widget, units):
    """Convert a 96-DPI layout measurement using Tk's pixels-per-point scale."""
    return round(units * float(widget.tk.call('tk', 'scaling')) * 72 / 96)


def fit_window(widget, width, height):
    area = windows.work_area() or (0, 0, widget.winfo_screenwidth(), widget.winfo_screenheight())
    left, top, right, bottom = area
    return min(px(widget, width), max(1, right - left - px(widget, 24))), min(
        px(widget, height), max(1, bottom - top - px(widget, 64)))


def logo(widget, name, size):
    image = tk.PhotoImage(master=widget, file=BRAND_ASSETS / name)
    # Integer sampling preserves the hard edges of the original pixel artwork.
    return image.subsample(max(1, round(image.width() / max(1, px(widget, size)))))


def show_splash(root):
    font = ui_font()
    splash = tk.Toplevel(root)
    splash.withdraw()
    splash.title(app_title())
    splash.overrideredirect(True)
    paper, purple = '#faf6f2', '#654a91'
    surface = tk.Frame(splash, bg=paper, highlightbackground='#cfc0dd', highlightthickness=1)
    surface.pack(fill='both', expand=True)
    tk.Frame(surface, bg=purple, height=px(root, 4)).pack(fill='x')
    splash.artwork = logo(splash, 'disk-inspector.png', 120)
    tk.Label(surface, image=splash.artwork, bg=paper, bd=0).pack(pady=(px(root, 30), px(root, 10)))
    tk.Label(surface, text='TaroKit', bg=paper, fg=purple, font=('Segoe UI', 13, 'bold')).pack()
    tk.Label(surface, text=t('app.brand_name'), bg=paper, fg='#30223f', font=(font, 22, 'bold')).pack(padx=px(root, 24))
    tk.Label(surface, text=app_tagline(), bg=paper, fg=purple, font=(font, 11, 'bold')).pack(pady=(px(root, 6), 0))
    tk.Label(surface, text=t('app.splash_starting'), bg=paper, fg='#665874', font=(font, 10)).pack(pady=(px(root, 12), px(root, 24)))
    splash.update_idletasks()
    width = max(px(root, 420), splash.winfo_reqwidth())
    height = splash.winfo_reqheight()
    left, top, right, bottom = windows.work_area() or (0, 0, splash.winfo_screenwidth(), splash.winfo_screenheight())
    x = left + max(0, (right - left - width) // 2)
    y = top + max(0, (bottom - top - height) // 2)
    splash.geometry(f'{width}x{height}+{x}+{y}')
    splash.deiconify()
    return splash


SPLASH_SECONDS = 2.0  # shortest time the splash stays up


def launch_with_splash(root, index_directory, start_page='dashboard', start_scope=None):
    root.withdraw()
    splash = show_splash(root)
    started = time.monotonic()

    def reveal():
        root.update_idletasks()
        root.attributes('-alpha', 1.0)
        splash.destroy()

    def initialize():
        try:
            app = App(root, index_directory, start_page=start_page, start_scope=start_scope)
        except Exception as error:
            splash.destroy()
            messagebox.showerror(t('app.startup_failed'), str(error), parent=root)
            root.destroy()
            return
        # A withdrawn window has no size, so pages that draw to its width would only draw once it is shown.
        # Map it fully transparent behind the splash instead, and let the first page finish drawing there.
        splash.attributes('-topmost', True)
        root.attributes('-alpha', 0.0)
        root.deiconify()
        root.update()
        app.settle()
        root.update()
        remaining = max(0, round((SPLASH_SECONDS - (time.monotonic() - started)) * 1000))
        root.after(remaining, reveal)

    root.after(40, initialize)
    return splash


class AboutPage:
    """Shown in the content area instead of a separate window."""

    busy = False
    cleanup_running = False

    def __init__(self, parent, app):
        font = ui_font()
        self.frame = tk.Frame(parent, bg=BG)
        unit = lambda size: px(app.root, size)
        tk.Label(self.frame, text=t('about.title'), bg=BG, fg=INK, font=(font, TITLE, 'bold'), anchor='w').pack(fill='x')
        card = tk.Frame(self.frame, bg=PANEL, highlightbackground=LINE, highlightthickness=1, padx=unit(24), pady=unit(20))
        card.pack(fill='x', pady=(unit(10), 0))
        head = tk.Frame(card, bg=PANEL)
        head.pack(fill='x')
        self.artwork = logo(app.root, 'disk-inspector.png', 72)
        tk.Label(head, image=self.artwork, bg=PANEL, bd=0).pack(side='left', padx=(0, unit(16)))
        text = tk.Frame(head, bg=PANEL)
        text.pack(side='left', fill='x', expand=True)
        tk.Label(text, text=app_title(), bg=PANEL, fg=INK, font=(font, 13, 'bold'), anchor='w').pack(fill='x')
        tk.Label(text, text=app_tagline(), bg=PANEL, fg='#654a91', font=(font, BODY, 'bold'), anchor='w').pack(fill='x', pady=(unit(2), 0))
        tk.Label(text, text=t('app.version', version=VERSION), bg=PANEL, fg=MUTED, font=(font, BODY), anchor='w').pack(fill='x', pady=(unit(2), 0))
        details = (
            t('about.desc_1'),
            t('about.desc_2'),
            t('about.desc_3', data_dir=DATA_DIR),
            t('about.license'),
        )
        for line in details:
            tk.Label(card, text=line, bg=PANEL, fg=INK, font=(font, BODY), anchor='w', justify='left',
                     wraplength=unit(820)).pack(fill='x', pady=(unit(10) if line is details[0] else unit(4), 0))
        tk.Label(card, text=t('about.kofi_prompt'), bg=PANEL, fg=INK, font=(font, BODY, 'bold'), anchor='w',
                 justify='left', wraplength=unit(820)).pack(fill='x', pady=(unit(16), 0))
        links = tk.Frame(card, bg=PANEL)
        links.pack(fill='x', pady=(unit(8), 0))
        button(links, t('about.website'), lambda: app.open_url(TAROKIT_URL), True).pack(side='left')
        self.kofi_badge = logo(app.root, 'kofi-button.png', 145)
        ttk.Button(links, image=self.kofi_badge, text=t('about.kofi'), compound='image',
                   cursor='hand2', command=lambda: app.open_url(KOFI_URL)).pack(side='left', padx=unit(8))
        button(links, t('about.open_data_dir'), lambda: app.shell(str(DATA_DIR))).pack(side='left')


class SettingsPage:
    """Application settings, language selection, and SQLite storage management."""

    busy = False
    cleanup_running = False

    def __init__(self, parent, app):
        self.app = app
        font = ui_font()
        unit = lambda size: px(app.root, size)
        self.frame = tk.Frame(parent, bg=BG)

        header = tk.Frame(self.frame, bg=BG)
        header.pack(fill='x')
        tk.Label(header, text=t('settings.title'), bg=BG, fg=INK, font=(font, TITLE, 'bold'), anchor='w').pack(fill='x')
        tk.Label(header, text=t('settings.subtitle'), bg=BG, fg=MUTED, font=(font, BODY), anchor='w',
                 justify='left').pack(fill='x', pady=(unit(2), unit(10)))

        box = tk.Frame(self.frame, bg=BG)
        box.pack(fill='both', expand=True)
        canvas = tk.Canvas(box, bg=BG, bd=0, highlightthickness=0, yscrollincrement=unit(30))
        scrollbar = ttk.Scrollbar(box, orient='vertical', command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.grid(row=0, column=0, sticky='nsew')
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)
        box.columnconfigure(1, minsize=scrollbar.winfo_reqwidth())

        body = tk.Frame(canvas, bg=BG)
        window_id = canvas.create_window(0, 0, window=body, anchor='nw')
        wrap_labels = []

        def sync_scroll(_=None):
            w = max(1, canvas.winfo_width())
            canvas.itemconfigure(window_id, width=w)
            canvas.configure(scrollregion=canvas.bbox(window_id))
            if body.winfo_reqheight() > canvas.winfo_height():
                scrollbar.grid(row=0, column=1, sticky='ns')
            else:
                scrollbar.grid_remove()
            wrap_w = max(unit(320), w - unit(64))
            for lbl in wrap_labels:
                lbl.configure(wraplength=wrap_w)

        def on_wheel(event):
            if scrollbar.winfo_ismapped():
                canvas.yview_scroll(-int(event.delta / 120), 'units')

        canvas.bind('<Configure>', sync_scroll)
        body.bind('<Configure>', sync_scroll)
        canvas.bind('<MouseWheel>', on_wheel)
        body.bind('<MouseWheel>', on_wheel)

        def make_card(section_key):
            card = tk.Frame(body, bg=PANEL, highlightbackground=LINE, highlightthickness=1,
                            padx=unit(20), pady=unit(16))
            card.pack(fill='x', pady=(0, unit(12)))
            card.bind('<MouseWheel>', on_wheel)
            lbl = tk.Label(card, text=t(section_key), bg=PANEL, fg=INK, font=(font, 11, 'bold'), anchor='w')
            lbl.pack(fill='x', pady=(0, unit(8)))
            lbl.bind('<MouseWheel>', on_wheel)
            return card

        def hint_label(card, key, pad_top=2, pad_bottom=8):
            lbl = tk.Label(card, text=t(key), bg=PANEL, fg=MUTED, font=(font, 9), anchor='w', justify='left',
                           wraplength=unit(780))
            lbl.pack(fill='x', padx=(unit(20), 0), pady=(unit(pad_top), unit(pad_bottom)))
            lbl.bind('<MouseWheel>', on_wheel)
            wrap_labels.append(lbl)
            return lbl

        # 1. General & language
        general = make_card('settings.section.general')
        lang_row = tk.Frame(general, bg=PANEL)
        lang_row.pack(fill='x', pady=(0, unit(10)))
        tk.Label(lang_row, text=t('about.language_label'), bg=PANEL, fg=INK, font=(font, BODY, 'bold')).pack(side='left', padx=(0, unit(10)))
        lang_box = ttk.Combobox(lang_row, textvariable=app.language_var, state='readonly', width=26,
                                values=[label for _, label in language_options()])
        lang_box.pack(side='left')
        lang_box.bind('<<ComboboxSelected>>', lambda _: app.change_language())

        update_row = tk.Frame(general, bg=PANEL)
        update_row.pack(fill='x', pady=(unit(2), 0))
        self.auto_update = tk.BooleanVar(value=updates.enabled())
        ttk.Checkbutton(update_row, text=t('update.auto_check'), variable=self.auto_update, style='Panel.TCheckbutton',
                        command=lambda: updates.set_enabled(self.auto_update.get())).pack(side='left')
        self.check_button = button(update_row, t('update.check_now'), lambda: app.check_updates(manual=True))
        self.check_button.pack(side='left', padx=(unit(10), 0))
        note = tk.Label(general, text=t('update.privacy_note'), bg=PANEL, fg=MUTED, font=(font, 8), anchor='w',
                        justify='left', wraplength=unit(780))
        note.pack(fill='x', pady=(unit(6), 0))
        note.bind('<MouseWheel>', on_wheel)
        wrap_labels.append(note)

        # 2. Scan database & SQLite management
        storage = make_card('settings.section.storage')
        ttk.Checkbutton(storage, text=t('settings.keep_scan_db'), variable=app.keep_scan_db,
                        style='Panel.TCheckbutton', command=self.on_toggle_keep_db).pack(anchor='w')
        hint_label(storage, 'settings.keep_scan_db_hint')

        self.baseline_check = ttk.Checkbutton(
            storage, text=t('settings.auto_baseline'), variable=app.auto_baseline,
            style='Panel.TCheckbutton', command=app.toggle_auto_baseline,
        )
        self.baseline_check.pack(anchor='w')
        hint_label(storage, 'settings.auto_baseline_hint')

        self.storage_var = tk.StringVar()
        storage_info = tk.Label(storage, textvariable=self.storage_var, bg=PANEL, fg=INK, font=(font, BODY),
                                anchor='w', justify='left', wraplength=unit(780))
        storage_info.pack(fill='x', pady=(unit(4), unit(8)))
        storage_info.bind('<MouseWheel>', on_wheel)
        wrap_labels.append(storage_info)

        storage_btns = tk.Frame(storage, bg=PANEL)
        storage_btns.pack(fill='x')
        button(storage_btns, t('settings.btn_delete_sql'), self.delete_sql).pack(side='left')
        button(storage_btns, t('about.open_data_dir'), lambda: app.shell(str(app.index_directory))).pack(side='left', padx=(unit(8), 0))

        self.storage_feedback = tk.StringVar(value='')
        tk.Label(storage, textvariable=self.storage_feedback, bg=PANEL, fg=MUTED, font=(font, 9), anchor='w').pack(fill='x', pady=(unit(6), 0))

        # 3. Scanning & analysis defaults
        scanning = make_card('settings.section.scanning')
        ttk.Checkbutton(scanning, text=t('settings.fast_scan_default'), variable=app.fast_scan,
                        style='Panel.TCheckbutton', command=app.toggle_fast_scan).pack(anchor='w')
        hint_label(scanning, 'settings.fast_scan_hint')

        fields = tk.Frame(scanning, bg=PANEL)
        fields.pack(fill='x', pady=(unit(2), unit(10)))
        for col, (label_key, var) in enumerate((
            ('settings.large_gb', app.large_threshold),
            ('settings.dupe_gb', app.threshold),
            ('settings.old_days', app.days),
        )):
            tk.Label(fields, text=t(label_key), bg=PANEL, fg=INK, font=(font, BODY)).pack(
                side='left', padx=(0 if col == 0 else unit(16), unit(6)))
            ttk.Entry(fields, textvariable=var, width=7).pack(side='left')

        scan_btns = tk.Frame(scanning, bg=PANEL)
        scan_btns.pack(fill='x')
        button(scan_btns, t('settings.btn_save_defaults'), self.save_defaults, True).pack(side='left')
        button(scan_btns, t('settings.btn_reset_defaults'), self.reset_defaults).pack(side='left', padx=(unit(8), 0))

        self.defaults_feedback = tk.StringVar(value='')
        tk.Label(scanning, textvariable=self.defaults_feedback, bg=PANEL, fg=MUTED, font=(font, 9), anchor='w').pack(fill='x', pady=(unit(6), 0))

        self.sync_baseline_state()
        self.refresh_storage()

    def sync_baseline_state(self):
        if self.app._keep_scan_db_enabled():
            self.baseline_check.state(['!disabled'])
        else:
            self.baseline_check.state(['disabled'])

    def on_toggle_keep_db(self):
        self.app.toggle_keep_scan_db()
        self.sync_baseline_state()

    def refresh_storage(self):
        stats = scan_storage_stats(self.app.index_directory)
        if stats['total_files'] == 0:
            self.storage_var.set(t('settings.storage_empty'))
        else:
            self.storage_var.set(t(
                'settings.storage_summary',
                scan=pretty(stats['scan_bytes']),
                scan_count=stats['scan_files'],
                baselines=pretty(stats['baseline_bytes']),
                baseline_count=stats['baseline_files'],
                total=pretty(stats['total_bytes']),
            ))

    def delete_sql(self):
        outcome = self.app.delete_scan_databases()
        if outcome is None or outcome is False:
            return
        deleted_count, freed_bytes = outcome
        if deleted_count == 0:
            self.storage_feedback.set(t('settings.delete_sql_empty'))
        else:
            self.storage_feedback.set(t('settings.delete_sql_done', count=deleted_count, size=pretty(freed_bytes)))
        self.refresh_storage()

    def save_defaults(self):
        if (self.app.minimum(variable=self.app.large_threshold) is None
                or self.app.minimum(variable=self.app.threshold) is None
                or self.app.old_days() is None):
            return
        i18n.update_settings(
            large_threshold_gb=self.app.large_threshold.get().strip(),
            dupe_threshold_gb=self.app.threshold.get().strip(),
            old_days=self.app.days.get().strip(),
        )
        self.defaults_feedback.set(t('settings.defaults_saved'))

    def reset_defaults(self):
        self.app.large_threshold.set('0.5')
        self.app.threshold.set('1')
        self.app.days.set('365')
        i18n.update_settings(large_threshold_gb='0.5', dupe_threshold_gb='1', old_days='365')
        self.defaults_feedback.set(t('settings.defaults_reset'))

    def ensure(self):
        self.storage_feedback.set('')
        self.defaults_feedback.set('')
        self.sync_baseline_state()
        self.refresh_storage()


class App:
    def __init__(self, root, index_directory, *, start_page='dashboard', start_scope=None):
        self.root = root
        self.index_directory = Path(index_directory)
        self.database = None
        self.db = None
        self.pending_database = None
        self.pending_preview = None
        self.preview_database = None
        self.preview_db = None
        self.preview_stats = None
        self.preview_elapsed = None
        self.session_scan = None
        self.models_database = self.index_directory / 'model-audit.sqlite'
        self.models_db = engine.connect(self.models_database)
        self.models_db.execute(comfy.SCHEMA)
        self.models_db.execute('PRAGMA journal_mode=WAL')
        self.model_roots, self.workflow_roots = [], []
        self.model_filter = tk.StringVar(value=t('filter.models_all'))
        self.model_group_by = 'kind'
        self.model_group = None  # the treemap group being drilled into, or None for all groups
        self.model_checked = set()  # paths ticked for removal; only unused models can be ticked
        self.model_cleanup = False
        self.model_summary = None
        saved_settings = i18n.read_settings()
        self.verdict_filter = tk.StringVar(value=t('filter.all'))
        self.large_threshold = tk.StringVar(value=str(saved_settings.get('large_threshold_gb', '0.5')))
        self.language_var = tk.StringVar(value=dict(language_options()).get(i18n.configured_locale(), t('lang.auto')))
        self.keep_scan_db = tk.BooleanVar(value=bool(saved_settings.get('keep_scan_db', True)))
        self.auto_baseline = tk.BooleanVar(value=bool(saved_settings.get('auto_baseline', True)))
        self.pages = {}
        self.page_count = (None, None)
        self.view_token = 0
        self.view_connection = None
        self.loading_count = False
        self.download_cache = (None, [])
        self.drive_list = windows.drives()
        self.volume_labels = {path: windows.volume_label(path) for path, _ in self.drive_list}
        self.cancel = threading.Event()
        self.events = queue.Queue()
        self.job = None
        self.worker = None
        self.closing = False
        self.close_prompt = False
        self.mode = 'overview'
        self.active_page = 'dashboard'
        self.page = 0
        self.sort = ('size', True)
        self.folder = self.file_folder = self.type_filter = self.age_filter = None
        self.count = self.total = self.skipped = 0
        self.dupe_summary = None
        self.dupe_issues = []
        self.scan_date = None
        self.partial = False
        self.baseline_info = self.plan_info = None
        self.baseline_lock = threading.Lock()
        self.upgrade_lock = threading.Lock()
        self.growth_baselines = []
        self.growth_choice = tk.StringVar()
        self.growth_selected_path = None
        self.growth_combo = None
        self.target = tk.StringVar(value='20')
        self.plan_volume = tk.StringVar(value=next((p for p, f in self.drive_list if f), ''))
        self.scope = tk.StringVar(value=scope_all())
        self.scope_trace_id = None
        self.fast_scan = tk.BooleanVar(value=bool(saved_settings.get('fast_scan', True)))
        self.selected_folder = ''
        self.threshold = tk.StringVar(value=str(saved_settings.get('dupe_threshold_gb', '1')))
        self.days = tk.StringVar(value=str(saved_settings.get('old_days', '365')))
        self.search = tk.StringVar()
        self.query_text = ''
        self.status = tk.StringVar(value=t('status.initial'))
        self.detail = tk.StringVar(value='')
        self.empty_text = ''
        self.page_text = tk.StringVar()
        self.metrics = [tk.StringVar(value='—') for _ in range(4)]
        self.card_bars = []
        self.viz_cache = None
        self.pending_viz_key = None
        self.rows = {}
        self.nav = {}
        self.chart_data = []
        self.chart_paths = {}
        self.chart_tooltips = {}
        self.chart_tile_colors = {}
        self.chart_special_actions = {}
        self.chart_hover_tag = None
        self.chart_tooltip_win = None
        self.update_info = None
        self.update_checking = False
        self.chart_expanded = False
        self.chart_parent_total = 0
        self.is_admin = cleaners.is_admin()
        self.mft_chip = None
        self.root.title(self.window_title())
        self.brand_mark = logo(self.root, 'disk-inspector.png', 40)
        self.root.iconbitmap(default=str(BRAND_ASSETS / 'disk-inspector.ico'))
        width, height = fit_window(root, 1360, 880)
        self.compact = width < px(root, 1140)
        self.short_window = height < px(root, 560)
        self.root.geometry(f'{width}x{height}')
        self.root.minsize(*fit_window(root, 1000, 680))
        self.root.configure(background=BG)
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        self.style()
        self.build()
        self.restore_scan()
        self.restore_models()
        if start_scope and start_scope in [path for path, _ in self.drive_list]:
            self.scope.set(start_scope)
        target_page = start_page if start_page in (PAGE_KEYS | set(modes())) else 'dashboard'
        self.show(target_page)
        self.root.after(80, self.poll)
        self.root.after(4000, self.auto_update_check)

    def style(self):
        font = ui_font()
        style = ttk.Style()
        style.theme_use('clam')
        style.configure('.', font=(font, BODY), background=BG, foreground=INK)
        padding = (px(self.root, 10), px(self.root, 3 if self.short_window else 6))
        style.configure('TButton', background=PANEL, foreground=INK, padding=padding, bordercolor=LINE)
        style.map('TButton', background=[('active', PALE)], foreground=[('disabled', '#8190a6')])
        style.configure('Primary.TButton', background=ACCENT, foreground='white', bordercolor=ACCENT)
        style.map('Primary.TButton', background=[('disabled', '#d4ddec'), ('active', '#51366e')],
                  foreground=[('disabled', MUTED), ('!disabled', 'white')])
        style.configure('Treeview', background=PANEL, fieldbackground=PANEL, bordercolor=LINE,
                        rowheight=px(self.root, 26), font=(font, BODY), foreground=INK)
        style.configure('Treeview.Heading', background='#eee9f2', foreground=INK, font=(font, BODY, 'bold'), padding=5)
        style.map('Treeview', background=[('selected', ACCENT)], foreground=[('selected', 'white')])
        style.configure('Horizontal.TProgressbar', troughcolor='#e8e0ee', background=ACCENT, bordercolor=BG)
        style.configure('Panel.TCheckbutton', background=PANEL)
        style.map('Panel.TCheckbutton', background=[('active', PANEL)])

    def build(self):
        font = ui_font()
        unit = lambda size: px(self.root, size)
        side = tk.Frame(self.root, bg=NAV, width=unit(206))
        self.side = side
        side.pack(side='left', fill='y')
        side.pack_propagate(False)
        brand = tk.Frame(side, bg=NAV)
        brand.pack(fill='x', padx=unit(16), pady=(unit(20), unit(16)))
        tk.Label(brand, image=self.brand_mark, bg=NAV, bd=0).pack(side='left', padx=(0, unit(9)))
        brand_text = tk.Frame(brand, bg=NAV)
        brand_text.pack(side='left', fill='x', expand=True)
        tk.Label(brand_text, text='TaroKit', bg=NAV, fg='#c9b6e7', font=('Segoe UI', 9, 'bold'), anchor='w').pack(fill='x')
        tk.Label(brand_text, text=t('app.brand_sidebar'), bg=NAV, fg='white', font=(font, 13, 'bold'), anchor='w', justify='left').pack(fill='x')
        tk.Label(side, text=app_tagline(), bg=NAV, fg='#c9b6e7', font=(font, 9), anchor='w').pack(fill='x', padx=unit(18), pady=(0, unit(8)))
        button(side, t('nav.windows_storage'), lambda: self.shell('ms-settings:storagesense')).pack(side='bottom', fill='x', padx=unit(12), pady=(0, unit(12)))
        button(side, t('nav.open_recycle_bin'), lambda: self.shell('shell:RecycleBinFolder')).pack(side='bottom', fill='x', padx=unit(12), pady=unit(7))
        button(side, t('nav.about_ver', version=VERSION), self.about).pack(side='bottom', fill='x', padx=unit(12))
        button(side, t('nav.settings'), self.open_settings).pack(side='bottom', fill='x', padx=unit(12), pady=(0, unit(7)))
        nav_area = tk.Frame(side, bg=NAV)
        nav_area.pack(fill='both', expand=True)
        nav_canvas = tk.Canvas(nav_area, bg=NAV, bd=0, highlightthickness=0, yscrollincrement=unit(30))
        nav_canvas.grid(row=0, column=0, sticky='nsew')
        nav_area.rowconfigure(0, weight=1)
        nav_area.columnconfigure(0, weight=1)
        nav_bar = ttk.Scrollbar(nav_area, orient='vertical', command=nav_canvas.yview)
        nav_canvas.configure(yscrollcommand=nav_bar.set)
        nav_items = tk.Frame(nav_canvas, bg=NAV)
        nav_window = nav_canvas.create_window(0, 0, window=nav_items, anchor='nw')

        def update_navigation(_):
            nav_canvas.itemconfigure(nav_window, width=nav_canvas.winfo_width())
            nav_canvas.configure(scrollregion=nav_canvas.bbox(nav_window))
            if nav_items.winfo_reqheight() > nav_canvas.winfo_height():
                nav_bar.grid(row=0, column=1, sticky='ns')
            else:
                nav_bar.grid_remove()

        def scroll_navigation(event):
            if nav_bar.winfo_ismapped():
                nav_canvas.yview_scroll(-int(event.delta / 120), 'units')

        nav_canvas.bind('<Configure>', update_navigation)
        nav_items.bind('<Configure>', update_navigation)
        for widget in (nav_canvas, nav_items):
            widget.bind('<MouseWheel>', scroll_navigation)
        p_titles = page_titles()
        m_titles = modes()
        for section, keys in navigation():
            if section:
                header = tk.Label(nav_items, text=section, bg=NAV, fg='#c0adcc', font=(font, 9), anchor='w')
                header.pack(fill='x', padx=unit(16), pady=(unit(10), unit(2)))
                header.bind('<MouseWheel>', scroll_navigation)
            for key in keys:
                title = p_titles.get(key) or m_titles[key][0]
                item = tk.Button(nav_items, text=title, anchor='w', padx=unit(15), bg=NAV, fg='#f0eaf5',
                                 bd=0, relief='flat', activebackground=NAV_HOVER, activeforeground='white',
                                 font=(font, 10, 'bold'), command=lambda mode=key: self.show(mode))
                item.pack(fill='x', padx=unit(10), ipady=unit(4), pady=1)
                item.bind('<MouseWheel>', scroll_navigation)
                self.nav[key] = item

        outer = tk.Frame(self.root, bg=BG, padx=unit(16 if self.compact else 22), pady=unit(10 if self.compact else 16))
        outer.pack(side='left', fill='both', expand=True)
        self.outer = outer
        self.banner_slot = tk.Frame(outer, bg=BG)
        self.banner_slot.pack(fill='x')
        self.render_update_banner()
        main = tk.Frame(outer, bg=BG)
        self.scan_view = main
        top = ttk.Frame(main)
        top.pack(fill='x')
        ttk.Label(top, text=t('scope.label')).pack(side='left', padx=(0, 8))
        ttk.Combobox(top, textvariable=self.scope, state='readonly', width=24,
                     values=[scope_all(), *[path for path, _ in self.drive_list], scope_custom()]).pack(side='left')
        button(top, t('scope.choose_folder'), self.choose_folder).pack(side='left', padx=6)
        self.scan_button = button(top, t('btn.start_scan'), self.start_scan, True)
        self.scan_button.pack(side='left', padx=3)
        self.stop_button = button(top, t('btn.stop'), self.stop)
        self.stop_button.pack(side='left', padx=3)
        self.stop_button.state(['disabled'])
        scope_info = ttk.Frame(main)
        scope_info.pack(fill='x', pady=(4, 10))
        self.fast_check = ttk.Checkbutton(scope_info, text=t('scope.fast_scan'), variable=self.fast_scan,
                                          command=self.toggle_fast_scan)
        self.fast_check.pack(side='right', padx=(unit(8), 0))
        self.mft_chip = tk.Frame(scope_info, bg=BG)
        self.mft_chip.pack(side='right', padx=(unit(8), 0))
        self.update_mft_status()
        self.scope_path = ttk.Label(scope_info, foreground=MUTED, wraplength=unit(640))
        self.scope_path.pack(side='left', fill='x', expand=True)
        if self.scope_trace_id is not None:
            try:
                self.scope.trace_remove('write', self.scope_trace_id)
            except tk.TclError:
                pass
        self.scope_trace_id = self.scope.trace_add('write', lambda *_: self.update_scope())
        self.update_scope()

        cards = tk.Frame(main, bg=BG)
        cards.pack(fill='x', pady=(0, 13))
        self.card_bars = []
        for index, title in enumerate((t('card.scanned_files'), t('card.total_size'), t('card.deletable'), t('card.duplicates'))):
            card = tk.Frame(cards, bg=PANEL, highlightbackground=LINE, highlightthickness=1,
                            padx=unit(12), pady=unit(3 if self.short_window else 7))
            card.grid(row=0, column=index, sticky='nsew', padx=(0, 7 if index < 3 else 0))
            cards.columnconfigure(index, weight=1, uniform='card')
            tk.Label(card, text=title, bg=PANEL, fg=MUTED, font=(font, 8), anchor='w').pack(fill='x')
            tk.Label(card, textvariable=self.metrics[index], bg=PANEL, fg=ACCENT, font=('Segoe UI', 15, 'bold'), anchor='w').pack(fill='x')
            bar = charts.MiniBar(card)
            bar.pack(fill='x', pady=(unit(4), 0))
            self.card_bars.append(bar)

        heading = ttk.Frame(main)
        heading.pack(fill='x')
        self.title = tk.Label(heading, bg=BG, fg=INK, font=(font, TITLE, 'bold'), anchor='w')
        self.title.pack(side='left')
        self.breadcrumb_bar = tk.Frame(heading, bg=BG)
        self.breadcrumb_bar.pack(side='left', padx=(12, 0), fill='x', expand=True)
        self.subtitle = ttk.Label(main, foreground=MUTED)
        self.subtitle.pack(fill='x', pady=(1, 7))

        self.tools = ttk.Frame(main)
        self.tools.pack(fill='x', pady=(0, 7))
        search = ttk.Entry(self.tools, textvariable=self.search, width=22)
        search.pack(side='left')
        search.bind('<Return>', lambda _: self.apply_filter())
        button(self.tools, t('btn.search'), self.apply_filter).pack(side='left', padx=(4, 4))
        self.back_button = button(self.tools, t('btn.up_level'), self.back)
        self.back_button.pack(side='left', padx=(0, 9))
        if self.compact:
            self.criteria = ttk.Frame(main)
        else:
            self.criteria = ttk.Frame(self.tools)
            self.criteria.pack(side='left')
        self.export_button = button(self.tools, t('btn.export_csv'), self.export)
        self.export_button.pack(side='right')
        self.compare_button = button(main, t('btn.compare_content'), self.start_compare, True)
        chart_height = 84 if self.short_window else 150 if self.compact else 190
        self.chart = tk.Canvas(main, height=unit(chart_height), bg=PANEL, highlightthickness=1, highlightbackground=LINE)
        self.chart.bind('<Configure>', lambda _: self.draw_chart())
        self.chart.bind('<Button-1>', self.chart_click)
        self.chart.bind('<Button-3>', self.chart_context_menu)
        self.chart.bind('<Motion>', self.chart_motion)
        self.chart.bind('<Leave>', self.chart_leave)
        self.viz_chart = charts.ChartCanvas(main, height=76)
        self.model_bar = ttk.Frame(main)

        table_frame = ttk.Frame(main)
        self.table_frame = table_frame
        self.table = ttk.Treeview(table_frame, show='headings', selectmode='extended')
        vertical = ttk.Scrollbar(table_frame, orient='vertical', command=self.table.yview)
        horizontal = ttk.Scrollbar(table_frame, orient='horizontal', command=self.table.xview)
        self.table.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.table.grid(row=0, column=0, sticky='nsew')
        vertical.grid(row=0, column=1, sticky='ns')
        horizontal.grid(row=1, column=0, sticky='ew')
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        self.table.tag_configure('stripe', background='#f8f6fa')
        for advice, (color, background) in VERDICT_COLORS.items():
            self.table.tag_configure(advice, foreground=color, background=background)
        self.table.bind('<<TreeviewSelect>>', lambda _: self.describe_selection())
        self.table.bind('<Double-1>', self.activate_row)
        self.table.bind('<Button-1>', self.click_model_tick)
        self.table.bind('<space>', lambda _: self.toggle_model_tick(self.table.focus()))

        footer = ttk.Frame(main)
        footer.pack(side='bottom', fill='x')
        actions = ttk.Frame(footer)
        actions.pack(fill='x', pady=(6, 4))
        self.reveal_button = button(actions, t('btn.reveal_explorer'), self.open_selection)
        self.reveal_button.pack(side='left')
        self.recycle_button = button(actions, t('btn.preview_recycle'), self.preview)
        self.recycle_button.pack(side='left', padx=8)
        self.folder_button = button(actions, t('btn.view_folder_files'), self.open_folder_files)
        self.folder_button.pack(side='left')
        self.keep_button = button(actions, t('btn.view_keep_copy'), self.open_keep)
        self.keep_button.pack(side='left')
        self.references_button = button(actions, t('btn.view_references'), self.show_references)
        self.memory_button = button(actions, t('btn.virtual_memory'), lambda: self.shell('SystemPropertiesPerformance.exe'))
        self.next_button = button(actions, t('btn.next_page'), lambda: self.change_page(1))
        self.next_button.pack(side='right')
        ttk.Label(actions, textvariable=self.page_text, foreground=MUTED).pack(side='right', padx=7)
        self.prev_button = button(actions, t('btn.prev_page'), lambda: self.change_page(-1))
        self.prev_button.pack(side='right')
        detail = ttk.Label(footer, textvariable=self.detail, foreground=INK, wraplength=unit(790))
        detail.pack(fill='x', pady=(1, 5))
        self.progress = ttk.Progressbar(footer, mode='indeterminate')
        self.progress.pack(fill='x', pady=(2, 4))
        status = ttk.Label(footer, textvariable=self.status, foreground=MUTED, wraplength=unit(845))
        status.pack(fill='x')
        table_frame.pack(fill='both', expand=True)

        def wrap_main(event):
            length = max(1, event.width)
            self.scope_path.configure(wraplength=max(1, length - self.fast_check.winfo_reqwidth()
                                                     - self.mft_chip.winfo_reqwidth() - unit(16)))
            for label in (self.subtitle, detail, status):
                label.configure(wraplength=length)

        main.bind('<Configure>', wrap_main)

    def change_language(self):
        label = self.language_var.get()
        label_to_code = {lbl: code for code, lbl in language_options()}
        code = label_to_code.get(label, 'auto')
        if code == i18n.configured_locale():
            return
        if self.job or any(getattr(page, 'busy', False) for page in self.pages.values()):
            messagebox.showinfo(t('quick.busy_title'), t('lang.busy_msg'), parent=self.root)
            self.language_var.set(dict(language_options()).get(i18n.configured_locale(), t('lang.auto')))
            return
        # Capture logical state using current locale before switching.
        current_scope = self.scope.get()
        if current_scope == scope_all():
            scope_kind = 'all'
        elif current_scope == scope_custom():
            scope_kind = 'custom'
        else:
            scope_kind = current_scope
        verdict_code = {lbl: c for c, lbl in verdict_filter_options()}.get(self.verdict_filter.get(), 'all')
        model_code = {lbl: c for c, lbl in model_filter_options()}.get(self.model_filter.get(), 'all')
        saved_page_key = self.active_page
        saved_mode = self.mode
        saved_folder = self.folder
        saved_file_folder = self.file_folder
        saved_type = self.type_filter
        saved_age = self.age_filter
        saved_page_num = self.page
        saved_sort = self.sort
        saved_search = self.search.get()
        saved_query = self.query_text

        i18n.set_locale(code)
        self.hide_chart_tooltip()
        self.viz_chart.hide_tooltip()
        self.root.title(self.window_title())
        self.language_var.set(dict(language_options()).get(i18n.configured_locale(), t('lang.auto')))
        self.verdict_filter.set(dict(verdict_filter_options()).get(verdict_code, t('filter.all')))
        self.model_filter.set(dict(model_filter_options()).get(model_code, t('filter.models_all')))

        # Rebuild UI in-place while preserving scan DB and app state.
        if self.scope_trace_id is not None:
            try:
                self.scope.trace_remove('write', self.scope_trace_id)
            except tk.TclError:
                pass
            self.scope_trace_id = None
        self.scope.set(scope_all() if scope_kind == 'all' else scope_custom() if scope_kind == 'custom' else scope_kind)
        for widget in (self.side, self.outer):
            widget.destroy()
        self.pages.clear()
        self.nav.clear()
        self.rows.clear()
        self.chart_paths.clear()
        self.chart_tooltips.clear()
        self.download_cache = (None, [])
        self.page_count = (None, None)
        self.viz_cache = None
        self.pending_viz_key = None

        self.style()
        self.build()
        self.mode = saved_mode
        self.folder = saved_folder
        if self.db is None:
            self.status.set(t('status.initial'))
        elif self.scan_date:
            when = datetime.fromtimestamp(self.scan_date / 1e9).strftime('%Y-%m-%d %H:%M')
            state = t('status.partial_tag') if self.partial else ''
            self.status.set(t('status.restored_scan', when=when, state=state, scope=getattr(self, 'scan_scope', '')))
        self.update_cards()
        if saved_page_key in PAGE_KEYS:
            self.show(saved_page_key)
        else:
            self.show(saved_page_key, folder=saved_file_folder, kind=saved_type, age=saved_age,
                      preserve_state=(saved_page_num, saved_sort, saved_search, saved_query))

    def update_scope(self):
        scope = self.scope.get()
        if scope == scope_custom():
            label = self.selected_folder or t('scope.please_choose')
        else:
            roots = [path for path, fixed in self.drive_list if fixed] if scope == scope_all() else [scope]
            labels = []
            for path in roots:
                try:
                    usage = shutil.disk_usage(path)
                    labels.append(t('scope.drive_free', path=path, free=pretty(usage.free), total=pretty(usage.total)))
                except OSError:
                    labels.append(t('scope.drive_unreadable', path=path))
            label = '   ｜   '.join(labels) or t('scope.no_fixed_drives')
        self.scope_path.configure(text=label)

    def choose_folder(self):
        selected = filedialog.askdirectory(parent=self.root, initialdir=self.selected_folder or Path.home())
        if selected:
            self.selected_folder = selected
            self.scope.set(scope_custom())

    def shell(self, location):
        try:
            os.startfile(location)
        except OSError as error:
            messagebox.showerror(t('dialog.cannot_open'), str(error), parent=self.root)

    def open_url(self, url):
        try:
            if not webbrowser.open(url):
                raise OSError(url)
        except (OSError, webbrowser.Error) as error:
            messagebox.showerror(t('dialog.cannot_open'), str(error), parent=self.root)

    def about(self):
        self.show('about')

    def open_settings(self):
        self.show('settings')

    def _keep_scan_db_enabled(self):
        var = getattr(self, 'keep_scan_db', None)
        return True if var is None else bool(var.get())

    def _auto_baseline_enabled(self):
        var = getattr(self, 'auto_baseline', None)
        return True if var is None else bool(var.get())

    def toggle_fast_scan(self):
        i18n.update_settings(fast_scan=bool(self.fast_scan.get()))
        self.update_mft_status()

    def toggle_keep_scan_db(self):
        i18n.update_settings(keep_scan_db=bool(self.keep_scan_db.get()))

    def toggle_auto_baseline(self):
        i18n.update_settings(auto_baseline=bool(self.auto_baseline.get()))

    def delete_scan_databases(self):
        if self.job or self.cleanup_active or any(getattr(page, 'busy', False) for page in self.pages.values()):
            messagebox.showinfo(t('quick.busy_title'), t('settings.busy_msg'), parent=self.root)
            return False
        stats = scan_storage_stats(self.index_directory)
        if stats['total_files'] == 0 and self.db is None and self.session_scan is None:
            return (0, 0)
        if not messagebox.askyesno(
            t('settings.delete_sql_title'),
            t('settings.delete_sql_confirm', count=stats['total_files'], size=pretty(stats['total_bytes'])),
            default=messagebox.NO,
            parent=self.root,
        ):
            return None
        if self.db is not None:
            self.db.close()
            self.db = None
        self._close_preview_db(remove_file=True)
        for pending in (self.database, self.pending_database, self.pending_preview, self.session_scan):
            if pending is not None:
                remove_database(pending)
        self.database = self.pending_database = self.pending_preview = self.session_scan = None
        deleted_count, freed_bytes = purge_scan_databases(self.index_directory)
        self.count = self.total = self.skipped = 0
        self.scan_date = None
        self.partial = False
        self.scan_scope = ''
        self.dupe_summary, self.dupe_issues = None, []
        self.baseline_info = self.plan_info = None
        self.growth_selected_path = None
        self.download_cache = (None, [])
        self.page_count = (None, None)
        self.viz_cache = None
        self.pending_viz_key = None
        self.rows.clear()
        self.status.set(t('status.initial'))
        self.update_cards()
        self.page_finished()
        return deleted_count, freed_bytes

    def window_title(self):
        title = f'{app_title()} {VERSION}'
        return f"{title} · {t('admin.title_badge')}" if self.is_admin else title

    def relaunch_as_admin(self):
        if self.job or any(getattr(page, 'busy', False) for page in self.pages.values()):
            messagebox.showinfo(t('quick.busy_title'), t('quick.busy_msg'), parent=self.root)
            return
        target_page = self.active_page if self.active_page in PAGE_KEYS else self.mode
        args = ['--page', target_page]
        scope = self.scope.get()
        if target_page not in PAGE_KEYS and scope in [path for path, _ in self.drive_list]:
            args.extend(['--scope', scope])
        if cleaners.relaunch_as_admin(Path(__file__).with_name('app.py'), args):
            self.close()

    def update_mft_status(self):
        chip = self.mft_chip
        if chip is None or not chip.winfo_exists():
            return
        for child in chip.winfo_children():
            child.destroy()
        font = ui_font()
        if not self.fast_scan.get():
            tk.Label(chip, text=t('mft.status_off'), bg=BG, fg=MUTED, font=(font, 8)).pack(side='left')
        elif self.is_admin:
            tk.Label(chip, text='● ' + t('mft.status_ready'), bg=BG, fg='#18794e', font=(font, 8, 'bold')).pack(side='left')
        else:
            tk.Label(chip, text='● ' + t('mft.status_need_admin'), bg=BG, fg='#a15c07', font=(font, 8, 'bold')).pack(side='left')
            button(chip, t('admin.relaunch'), self.relaunch_as_admin).pack(side='left', padx=(px(self.root, 6), 0))

    def auto_update_check(self):
        if updates.due():
            self.check_updates(manual=False)

    def check_updates(self, manual=False):
        if self.update_checking:
            return
        self.update_checking = True

        def work():
            try:
                result, failed = updates.check(VERSION, manual=manual), False
            except Exception:
                result, failed = None, True
            self.events.put(('update_result', (manual, result, failed)))

        threading.Thread(target=work, daemon=True).start()

    def on_update_result(self, manual, result, failed):
        self.update_checking = False
        if failed or result is None:
            if manual:
                messagebox.showwarning(t('update.title'), t('update.failed'), parent=self.root)
            return
        if not result['update']:
            if manual:
                messagebox.showinfo(t('update.title'), t('update.up_to_date', version=VERSION), parent=self.root)
            return
        if manual or result['latest'] != updates.skipped():
            self.update_info = result
            self.render_update_banner()
        if manual and messagebox.askyesno(
                t('update.title'), t('update.available_prompt', latest=result['latest'], current=VERSION), parent=self.root):
            self.open_url(result['url'])

    def dismiss_update(self, skip_version=False):
        if skip_version and self.update_info:
            updates.skip(self.update_info['latest'])
        self.update_info = None
        self.render_update_banner()

    def render_update_banner(self):
        slot = getattr(self, 'banner_slot', None)
        if slot is None:
            return
        for child in slot.winfo_children():
            child.destroy()
        info = self.update_info
        if not info:
            slot.configure(height=1)
            return
        font = ui_font()
        unit = lambda size: px(self.root, size)
        bar = tk.Frame(slot, bg=PALE, highlightbackground='#cdb9e3', highlightthickness=1, padx=unit(12), pady=unit(6))
        bar.pack(fill='x', pady=(0, unit(8)))
        close = tk.Button(bar, text='×', bg=PALE, fg=MUTED, bd=0, relief='flat', cursor='hand2', font=(font, 11),
                          activebackground=PALE, command=self.dismiss_update)
        close.pack(side='right')
        button(bar, t('update.skip'), lambda: self.dismiss_update(skip_version=True)).pack(side='right', padx=(unit(6), unit(4)))
        button(bar, t('update.download'), lambda: self.open_url(info['url']), True).pack(side='right')
        text = tk.Frame(bar, bg=PALE)
        text.pack(side='left', fill='x', expand=True)
        tk.Label(text, text=t('update.banner', latest=info['latest'], current=VERSION), bg=PALE, fg=INK,
                 font=(font, BODY, 'bold'), anchor='w').pack(fill='x')
        if info.get('notes'):
            notes = tk.Label(text, text=info['notes'], bg=PALE, fg=MUTED, font=(font, 8), anchor='w', justify='left')
            notes.pack(fill='x')
            text.bind('<Configure>', lambda event: notes.configure(wraplength=max(1, event.width)))

    @property
    def result_db(self):
        return self.preview_db if self.job == 'scan' else self.db

    @property
    def active_database_path(self):
        return self.preview_database if self.job == 'scan' else self.database

    def _close_preview_db(self, remove_file=False):
        if self.preview_db is not None:
            try:
                self.preview_db.close()
            except sqlite3.Error:
                pass
            self.preview_db = None
        self.preview_stats = None
        self.preview_elapsed = None
        if remove_file and self.preview_database is not None:
            remove_database(self.preview_database)
            self.preview_database = None
        elif remove_file:
            self.preview_database = None

    def launch(self, name, status, task):
        if self.job:
            return
        self.job = name
        self.cancel.clear()
        self.status.set(status)
        self.scan_button.state(['disabled'])
        self.compare_button.state(['disabled'])
        self.stop_button.state(['!disabled'])
        self.recycle_button.state(['disabled'])
        self.export_button.state(['disabled'])
        self.progress.start(14)

        def run():
            try:
                result = task()
                self.events.put(('done', result))
            except engine.Cancelled:
                self.events.put(('cancelled', None))
            except Exception as error:
                self.events.put(('error', str(error)))

        self.worker = threading.Thread(target=run, daemon=name != 'cleanup')
        self.worker.start()

    def start_scan(self):
        if self.job:
            return
        scope = self.scope.get()
        if scope == scope_custom():
            if not self.selected_folder:
                self.choose_folder()
            roots = [self.selected_folder] if self.selected_folder else []
        elif scope == scope_all():
            roots = [path for path, fixed in self.drive_list if fixed]
        else:
            roots = [scope]
        if not roots:
            return
        fd, destination = tempfile.mkstemp(prefix='scan-', suffix='.sqlite', dir=self.index_directory)
        os.close(fd)
        fd_prev, preview_path = tempfile.mkstemp(prefix='preview-', suffix='.sqlite', dir=self.index_directory)
        os.close(fd_prev)
        Path(preview_path).unlink(missing_ok=True)
        self._close_preview_db(remove_file=True)
        self.pending_database = Path(destination)
        self.pending_preview = Path(preview_path)
        choice = 'all' if scope == scope_all() else 'custom' if scope == scope_custom() else scope
        self.pending_scope = choice, self.selected_folder
        self.scan_started = time.monotonic()
        self.scan_method = t('status.preparing_scan')
        fast = self.fast_scan.get()
        self.scan_fast = fast
        prev_meta = read_scan_metadata(self.index_directory) if self._keep_scan_db_enabled() else None
        self.scan_previous = previous_scan_seconds(prev_meta, ', '.join(roots), fast)
        if self._keep_scan_db_enabled():
            prev_db = (
                self.index_directory / prev_meta['database']
                if prev_meta and not prev_meta.get('partial') and (self.index_directory / prev_meta['database']).is_file()
                else None
            )
        else:
            prev_db = self.session_scan if self.session_scan and self.session_scan.is_file() else None
        self.scan_detail = t('status.preparing_scan_ellipsis')
        self.folder = None
        self.metrics[0].set('0')
        self.metrics[1].set(pretty(0))
        self.metrics[2].set('—')
        self.metrics[3].set('—')
        for bar in self.card_bars:
            bar.set_ratio(0)
        methods = {}

        def stage(root, message, selected):
            if selected:
                methods[root] = message
                message = t('scan.phase.classify', method=message)
            self.events.put(('scan_stage', (root, message, selected)))

        def phase(code):
            self.events.put(('scan_stage', ('', t(f'scan.phase.{code}'), False)))

        def on_preview(payload):
            self.events.put(('scan_preview', payload))

        def log_conflict(event, **fields):
            record = dict(event=event, timestamp_ns=time.time_ns(), scan=Path(destination).name, **fields)
            try:
                with (self.index_directory / 'mft-conflicts.jsonl').open('a', encoding='utf-8') as stream:
                    stream.write(json.dumps(record, ensure_ascii=True) + '\n')
            except OSError:
                pass  # An unavailable diagnostic file must not stop the inventory.

        def task():
            count, total, skipped, scan_info = engine.scan_to_file(
                destination, roots, self.cancel, self.report, (self.index_directory,),
                fast=fast, stage=stage, conflict_trace=log_conflict, phase=phase,
                cache_dir=self.index_directory, previous_db=prev_db,
                preview_db=preview_path, on_preview=on_preview,
            )
            methods.update(scan_info.get('methods') or {})
            return count, total, skipped, self.cancel.is_set(), ', '.join(roots), methods
        self.launch('scan', t('status.preparing_scan_ellipsis'), task)
        self.tick_scan()
        self.fast_check.state(['disabled'])
        target_mode = self.mode if self.active_page not in PAGE_KEYS else 'overview'
        self.show(target_mode)

    def scan_clock(self):
        text = t('status.scan_elapsed', elapsed=clock(time.monotonic() - self.scan_started))
        if self.scan_previous:
            text += ' · ' + t('status.scan_previous', previous=clock(self.scan_previous))
        return text

    def show_scan_status(self):
        if self.cancel.is_set():
            return
        if self.job == 'scan':
            self.status.set(f'{self.scan_clock()} · {self.scan_detail}')
        elif self.job == 'cleanup':
            elapsed = t('cleanup.elapsed_live', elapsed=clock(time.monotonic() - self.cleanup_started))
            self.status.set(f'{elapsed} · {self.cleanup_detail}')

    def tick_scan(self):
        """Keep the elapsed time moving even while a stage reports nothing (reading the MFT, say)."""
        if self.job in ('scan', 'cleanup') and not self.closing:
            self.show_scan_status()
            self.root.after(1000, self.tick_scan)

    def start_compare(self):
        if self.job or self.db is None:
            return
        minimum = self.minimum()
        if minimum is None:
            return
        def task():
            connection = engine.connect(self.database)
            try:
                return engine.compare(connection, minimum, self.cancel, self.report)
            finally:
                connection.close()
        if self.mode != 'dupes':
            self.show('dupes')
        self.launch('compare', t('status.comparing', min_size=pretty(minimum)), task)

    def report(self, *data):
        self.events.put(('progress', data))

    def stop(self):
        self.cancel.set()
        self.stop_button.state(['disabled'])
        self.status.set(t('status.stopping'))

    def poll(self):
        while True:
            try:
                event, value = self.events.get_nowait()
            except queue.Empty:
                break
            if self.closing:
                continue
            if event == 'view':
                token, columns, rows, chart, preserve = value
                if token == self.view_token:
                    label = self.count_label(self.page_count[1]) if not self.loading_count else (
                        t('page.counting', page=self.page + 1) if rows or self.page else '')
                    self.render_view(columns, rows, chart, preserve, label)
                continue
            if event == 'count':
                token, key, total = value
                self.page_count = (key, total)
                if token == self.view_token:
                    self.loading_count = False
                    self.page_text.set(self.count_label(total))
                continue
            if event == 'viz':
                token, mode, viz_payload = value
                if self.pending_viz_key is not None and self.pending_viz_key[0] == token:
                    self.viz_cache = (self.pending_viz_key[1], viz_payload)
                if token == self.view_token and mode == self.mode:
                    self.render_viz(mode, viz_payload)
                continue
            if event == 'cards':
                self.metrics[2].set(pretty(value))
                if len(self.card_bars) > 2:
                    self.card_bars[2].set_ratio(
                        min(1.0, value / self.total) if self.total else 0,
                        charts.VERDICT_COLORS['green'],
                    )
                continue
            if event == 'update_result':
                self.on_update_result(*value)
                continue
            if event == 'auto_baseline_saved':
                self.page_finished()
                if self.mode == 'growth':
                    self.refresh_growth_baselines()
                    if self.baseline_info is None and self.growth_baselines and not self.job:
                        self.auto_compare_growth()
                continue
            if event == 'db_upgraded':
                if self.database == value:
                    self.viz_cache = None
                    self.page_count = (None, None)
                    self.plan_info = None
                    if not self.job:
                        self.update_cards()
                        if self.active_page not in PAGE_KEYS:
                            self.refresh(preserve_scroll=True)
                continue
            if event == 'scan_preview':
                if self.job == 'scan' and not self.cancel.is_set():
                    p_path = Path(value['preview_db'])
                    if p_path.is_file():
                        self._close_preview_db()
                        try:
                            self.preview_db = engine.connect(p_path.resolve().as_uri() + '?mode=ro')
                            self.preview_database = p_path
                            stats = value.get('stats') or {}
                            self.preview_stats = stats
                            self.count = int(stats.get('count', 0))
                            self.total = int(stats.get('total', 0))
                            self.skipped = int(stats.get('skipped', 0))
                            self.preview_elapsed = float(value.get('elapsed', 0.0))
                            self.scan_method = t('status.scan_preview_saving', elapsed=self.preview_elapsed)
                            self.scan_detail = self.scan_method
                            self.show_scan_status()
                            self.update_cards()
                            self.refresh()
                        except (OSError, sqlite3.Error):
                            pass
                continue
            if event == 'scan_stage':
                root, message, selected = value
                if selected and self.preview_elapsed is None:
                    self.scan_method = message
                if self.preview_elapsed is not None:
                    prefix = t('status.scan_preview_saving', elapsed=self.preview_elapsed)
                    self.scan_detail = f'{prefix} · {message}'
                else:
                    self.scan_detail = f'{root} · {message}' if root else message
                self.show_scan_status()
            elif event == 'progress':
                if self.cancel.is_set() or self.preview_elapsed is not None:
                    continue
                first, second, third, path = value
                if self.job == 'scan':
                    self.metrics[0].set(f'{first:,}')
                    self.metrics[1].set(pretty(second))
                    now = time.monotonic()
                    rate = first / max(1, now - self.scan_started)
                    self.scan_detail = t('status.scan_progress', method=self.scan_method, rate=rate, skipped=third, path=path)
                    self.show_scan_status()
                elif self.job == 'compare':
                    self.status.set(t('status.compare_progress', checked=first, groups=second, path=path))
                elif self.job == 'cleanup':
                    self.cleanup_detail = t('status.cleanup_progress', current=first, total=second, path=path)
                    self.show_scan_status()
                elif self.job == 'plan':
                    self.status.set(t('status.plan_progress', current=first, total=second, reclaimed=pretty(third), path=path))
            else:
                self.finished(event, value)
        if (self.closing and (self.worker is None or not self.worker.is_alive())
                and not any(page.busy for page in self.pages.values())):
            self.destroy()
        else:
            self.root.after(80, self.poll)

    def finished(self, event, value):
        job, self.job = self.job, None
        self.progress.stop()
        self.stop_button.state(['disabled'])
        self.scan_button.state(['!disabled'])
        preserve_scan_scroll = False
        if job == 'scan':
            self.fast_check.state(['!disabled'])
            preserve_scan_scroll = (event == 'done' and self.preview_db is not None)
            self._close_preview_db(remove_file=True)
            if self.pending_preview is not None:
                remove_database(self.pending_preview)
                self.pending_preview = None
            try:
                if event == 'done':
                    self.finish_scan(self.pending_database, value)
                    if self.database == self.pending_database:
                        self.pending_database = None
            except (OSError, sqlite3.Error) as error:
                event, value = 'error', str(error)
            finally:
                if self.pending_database is not None:
                    remove_database(self.pending_database)
                    self.pending_database = None
        elif job == 'compare' and event == 'done':
            self.dupe_summary = value[:4]
            self.dupe_issues = value[4]
            self.plan_info = None
            checked, groups, logical, skipped = self.dupe_summary
            self.status.set(t('status.compare_done', checked=checked, groups=groups, logical=pretty(logical), skipped=skipped))
            self.page = 0
        elif job == 'export' and event == 'done':
            self.status.set(t('export.done', count=value[0], path=value[1]))
        elif job == 'save' and event == 'done':
            self.status.set(t('status.baseline_saved', path=value))
        elif job == 'growth' and event == 'done':
            self.baseline_info = value
            self.status.set(t('status.baseline_compared', count=value[1]))
            self.page = 0
        elif job == 'plan' and event == 'done':
            self.plan_info = value
            self.status.set(t('status.plan_done', count=value[3], skipped=value[4]))
            self.page = 0
        elif job == 'models' and event == 'done':
            self.model_summary = value
            self.save_model_audit(time.time())
            self.status.set(t('status.models_done', models=value[0], workflows=value[1], missing=value[2], skipped=value[3]))
            self.page = 0
        elif job == 'cleanup' and event == 'done' and self.model_cleanup:
            self.finish_model_cleanup(*value)
        elif job == 'cleanup' and event == 'done':
            moved, removed_bytes, errors, cleanup = value
            self.count -= moved
            self.total -= removed_bytes
            if moved:
                self.dupe_summary, self.dupe_issues = None, []
                self.plan_info = self.baseline_info = None
            self.update_scope()
            headline = t('status.cleanup_done', moved=moved, errors=len(errors))
            self.status.set(headline + '\n' + cleanup.space_summary())
            devpages.show_cleanup_report(self.root, lambda units: px(self.root, units), headline, cleanup, [], errors)
            self.page = 0
        if job == 'cleanup':
            self.model_cleanup = False
        if event == 'cancelled':
            self.status.set(t('status.cancelled'))
        elif event == 'error':
            self.status.set(t('status.aborted'))
            messagebox.showerror(t('dialog.aborted'), value, parent=self.root)
        self.update_cards()
        self.refresh(preserve_scroll=preserve_scan_scroll)
        self.page_finished()

    def finish_scan(self, database, value):
        count, total, skipped, stopped, scope, methods = value
        if stopped and (not count or not messagebox.askyesno(
                t('status.scan_partial_title'), t('status.scan_partial_prompt'),
                default=messagebox.NO, parent=self.root)):
            self.status.set(t('status.scan_kept') if self.db is not None else t('status.cancelled'))
            return
        captured = time.time_ns()
        elapsed = time.monotonic() - self.scan_started
        choice, folder = self.pending_scope
        connection = engine.connect(database.as_uri() + '?mode=rw')
        keep_db = self._keep_scan_db_enabled()
        persist = (not stopped) and keep_db
        previous = None
        try:
            connection.execute('SELECT 1 FROM files LIMIT 1').fetchone()
            if persist:
                previous = read_scan_metadata(self.index_directory)
                meta = {'database': database.name, 'count': count, 'total': total, 'skipped': skipped,
                        'date': captured, 'partial': False, 'scope': scope, 'choice': choice, 'folder': folder,
                        'elapsed': max(0.1, round(elapsed, 1)), 'fast': self.scan_fast}
                write_scan_metadata(self.index_directory, meta)
        except (OSError, sqlite3.Error):
            connection.close()
            raise

        if self.db is not None:
            self.db.close()
        if self.session_scan is not None and self.session_scan != database:
            remove_database(self.session_scan)
        self.database, self.db = database, connection
        self.session_scan = database if not persist else None
        self.count, self.total, self.skipped = count, total, skipped
        self.dupe_summary, self.dupe_issues = None, []
        self.baseline_info = self.plan_info = None
        self.growth_selected_path = None
        self.scan_date, self.partial, self.scan_scope = captured, stopped, scope
        label = t('status.scan_stopped') if stopped else t('status.scan_done')
        modes = ' ｜ '.join(f'{root} {method}' for root, method in methods.items()) or scope
        summary = t('status.scan_summary', label=label, elapsed=elapsed, skipped=skipped, modes=modes)
        if self.scan_previous and not stopped:
            summary += ' · ' + t('status.scan_previous', previous=clock(self.scan_previous))
        if not stopped and not keep_db:
            summary += ' · ' + t('settings.session_mode_badge')
        self.status.set(summary)
        if persist:
            if previous and previous['database'] != database.name:
                remove_database(self.index_directory / previous['database'])
            if self._auto_baseline_enabled():
                self.schedule_auto_baseline(database, captured)
            if self.mode == 'growth':
                self.root.after(80, self.auto_compare_growth)
        settings_page = getattr(self, 'pages', {}).get('settings')
        if settings_page is not None:
            settings_page.refresh_storage()

    def restore_scan(self):
        """Show the previous scan right away; a new scan only starts when the user asks."""
        if not self._keep_scan_db_enabled():
            return
        try:
            meta = read_scan_metadata(self.index_directory)
            if meta is None:
                return
            database = self.index_directory / meta['database']
            if not database.is_file():
                return
            connection = engine.connect(database.as_uri() + '?mode=rw')
        except (OSError, ValueError, KeyError, sqlite3.Error):
            return
        try:
            columns = {row[1] for row in connection.execute('PRAGMA table_info(files)')}
            if 'what' not in columns:
                raise sqlite3.Error('older index format')
            user_version = connection.execute('PRAGMA user_version').fetchone()[0]
            groups, reclaim = connection.execute(
                'SELECT count(*), coalesce(sum(r), 0) FROM (SELECT max(reclaim) AS r FROM duplicates GROUP BY digest)').fetchone()
        except sqlite3.Error:
            connection.close()
            return
        self.database, self.db = database, connection
        self.count, self.total, self.skipped = meta['count'], meta['total'], meta['skipped']
        self.scan_date, self.partial = meta['date'], meta.get('partial', False)
        self.scan_scope = meta.get('scope', '')
        if meta.get('folder'):
            self.selected_folder = meta['folder']
        saved_choice = meta.get('choice')
        if saved_choice in ('all', '所有本機固定磁碟'):
            self.scope.set(scope_all())
        elif saved_choice in ('custom', '自訂資料夾'):
            self.scope.set(scope_custom())
        elif saved_choice in [path for path, _ in self.drive_list]:
            self.scope.set(saved_choice)
        if groups:
            self.dupe_summary = (0, groups, reclaim, 0)
        when = datetime.fromtimestamp(self.scan_date / 1e9).strftime('%Y-%m-%d %H:%M')
        state = t('status.partial_tag') if self.partial else ''
        self.status.set(t('status.restored_scan', when=when, state=state, scope=self.scan_scope))
        self.update_cards()
        if not self.partial and self.scan_date:
            self.schedule_auto_baseline(self.database, self.scan_date)
        if user_version < engine.SCHEMA_VERSION:
            self.schedule_db_upgrade(self.database)

    def restore_models(self):
        try:
            meta = json.loads((self.index_directory / 'model-audit.json').read_text(encoding='utf-8'))
            self.model_summary = (*meta['summary'], [])
            self.model_roots, self.workflow_roots = meta.get('models', []), meta.get('workflows', [])
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def update_cards(self):
        if self.result_db is None:
            for metric in self.metrics:
                metric.set('—')
            for bar in self.card_bars:
                bar.set_ratio(0)
            return
        self.metrics[0].set(f'{self.count:,}')
        self.metrics[1].set(pretty(self.total))
        if self.job == 'scan' and self.preview_stats is not None:
            green_val = int(self.preview_stats.get('green_bytes', 0))
            self.metrics[2].set(pretty(green_val))
            if len(self.card_bars) == 4:
                full_ratio = 1.0 if self.total > 0 else 0
                self.card_bars[0].set_ratio(full_ratio, charts.ACCENT)
                self.card_bars[1].set_ratio(full_ratio, charts.ACCENT)
                self.card_bars[2].set_ratio(
                    min(1.0, green_val / self.total) if self.total else 0,
                    charts.VERDICT_COLORS['green'],
                )
                self.card_bars[3].set_ratio(0, charts.VERDICT_COLORS['amber'])
            self.metrics[3].set('—')
            return
        self.metrics[2].set(t('label.calculating'))
        if len(self.card_bars) == 4:
            full_ratio = 1.0 if self.total > 0 else 0
            self.card_bars[0].set_ratio(full_ratio, charts.ACCENT)
            self.card_bars[1].set_ratio(full_ratio, charts.ACCENT)
            self.card_bars[2].set_ratio(0, charts.VERDICT_COLORS['green'])
            dupe_ratio = min(1.0, self.dupe_summary[2] / self.total) if self.dupe_summary and self.total else 0
            self.card_bars[3].set_ratio(dupe_ratio, charts.VERDICT_COLORS['amber'])
        db_path = self.active_database_path
        if db_path is None:
            return
        uri = db_path.resolve().as_uri() + '?mode=ro'

        def work():
            connection = engine.connect(uri)
            try:
                tbl = 'files_raw' if engine.is_normalized(connection) else 'files'
                self.events.put(('cards', connection.execute(
                    f'SELECT coalesce(sum(size), 0) FROM {tbl} WHERE advice IN (?, ?)',
                    verdict.db_values(verdict.GREEN)).fetchone()[0]))
            except sqlite3.Error:
                pass
            finally:
                connection.close()

        threading.Thread(target=work, daemon=True).start()
        self.metrics[3].set(pretty(self.dupe_summary[2]) if self.dupe_summary else '—')

    @property
    def cleanup_active(self):
        return self.job == 'cleanup' or any(page.busy and page.cleanup_running for page in self.pages.values())

    def close(self):
        if self.closing or self.close_prompt:
            return
        if not self.job and not any(page.busy for page in self.pages.values()):
            self.destroy()
            return
        wait = False
        if self.cleanup_active:
            self.close_prompt = True
            try:
                wait = messagebox.askyesnocancel(t('cleanup.close_title'), t('cleanup.close_prompt'),
                                                 default=messagebox.CANCEL, parent=self.root)
            finally:
                self.close_prompt = False
            if wait is None:
                return
        self.closing = True
        self.status.set(t('cleanup.close_waiting'))
        if self.job != 'cleanup' or not wait:
            self.cancel.set()
        for page in self.pages.values():
            if page.busy:
                page.status.set(t('cleanup.close_waiting'))
                if not page.cleanup_running or not wait:
                    page.cancel.set()
        self.root.attributes('-disabled', True)

    def destroy(self):
        if self.db is not None:
            self.db.close()
        self._close_preview_db(remove_file=True)
        for database in (self.pending_database, self.pending_preview, self.session_scan):
            if database is not None:
                remove_database(database)
        self.models_db.close()
        self.root.destroy()

    def minimum(self, quiet=False, variable=None):
        try:
            value = float((variable if variable is not None else self.threshold).get())
            if not math.isfinite(value) or not 0 < value <= 100_000:
                raise ValueError
            return max(1, round(value * engine.GIB))
        except ValueError:
            if not quiet:
                messagebox.showerror(t('dialog.invalid_threshold_title'), t('dialog.invalid_threshold_msg'), parent=self.root)
            return None

    def old_days(self, quiet=False):
        try:
            value = int(self.days.get())
            if not 1 <= value <= 36500:
                raise ValueError
            return value
        except ValueError:
            if not quiet:
                messagebox.showerror(t('dialog.invalid_days_title'), t('dialog.invalid_days_msg'), parent=self.root)
            return None

    def page_finished(self):
        """Some background work ended: bring the dashboard up to date if it is on screen."""
        dashboard_page = self.pages.get('dashboard')
        if dashboard_page is not None and self.active_page == 'dashboard' and not self.closing:
            dashboard_page.update()

    def settle(self):
        """Finish any layout the first page put off, so it is complete when the window appears."""
        settle = getattr(self.pages.get(self.active_page), 'settle', None)
        if settle is not None:
            settle()

    def page_for(self, mode):
        if mode not in self.pages:
            factory = {'dashboard': dashboard.Dashboard, 'quick': devpages.QuickClean,
                       'projects': devpages.ProjectArtifacts, 'ai': aipage.AiModels,
                       'games': gamespage.GameLibrary, 'settings': SettingsPage, 'about': AboutPage}[mode]
            self.pages[mode] = factory(self.outer, self)
        return self.pages[mode]

    def show(self, mode, *, folder=None, kind=None, age=None, preserve_state=None):
        self.hide_chart_tooltip()
        self.viz_chart.hide_tooltip()
        self.active_page = mode
        for key, widget in self.nav.items():
            widget.configure(bg=NAV_HOVER if key == mode else NAV)
        if mode in PAGE_KEYS:
            self.scan_view.pack_forget()
            for page in self.pages.values():
                page.frame.pack_forget()
            page = self.page_for(mode)
            page.frame.pack(fill='both', expand=True)
            if hasattr(page, 'ensure'):
                page.ensure()
            return
        for page in self.pages.values():
            page.frame.pack_forget()
        if not self.scan_view.winfo_manager():
            self.scan_view.pack(fill='both', expand=True)
        self.mode = mode
        self.file_folder, self.type_filter, self.age_filter = folder, kind, age
        if preserve_state is not None:
            self.page, self.sort, saved_search, self.query_text = preserve_state
            self.search.set(saved_search)
        else:
            self.page = 0
            self.sort = ('rank', False) if mode == 'plan' else ('delta', True) if mode == 'growth' else ('size', True)
            self.search.set('')
            self.query_text = ''
        font = ui_font()
        title, subtitle = modes()[mode]
        self.title.configure(text=title)
        self.subtitle.configure(text=subtitle)
        for child in self.criteria.winfo_children():
            child.destroy()
        self.model_group = None
        self.compare_button.pack_forget()
        self.chart.pack_forget()
        self.viz_chart.hide_tooltip()
        self.viz_chart.pack_forget()
        self.model_bar.pack_forget()
        for child in self.model_bar.winfo_children():
            child.destroy()
        if mode == 'models':
            self.model_bar.pack(fill='x', pady=(0, 6), before=self.table_frame)
        if mode in ('large', 'dupes', 'old'):
            label, variable = ((t('label.min_days'), self.days) if mode == 'old' else (t('label.min_gb'), self.large_threshold)
                               if mode == 'large' else (t('label.min_gb'), self.threshold))
            ttk.Label(self.criteria, text=label).pack(side='left', padx=(0, 4))
            entry = ttk.Entry(self.criteria, textvariable=variable, width=7)
            entry.pack(side='left')
            entry.bind('<Return>', lambda _: self.start_compare() if mode == 'dupes' else self.apply_filter())
            if mode == 'dupes':
                self.compare_button.pack(in_=self.criteria, side='left', padx=6)
            else:
                button(self.criteria, t('btn.apply'), self.apply_filter).pack(side='left', padx=4)
        if mode == 'overview':
            self.chart.pack(fill='x', pady=(0, 8), before=self.table_frame)
        elif mode in VIZ_MODES:
            self.viz_chart.clear()
            self.viz_chart.pack(fill='x', pady=(0, 8), before=self.table_frame)
        if mode == 'growth':
            ttk.Label(self.criteria, text=t('label.baseline')).pack(side='left', padx=(0, 4))
            self.growth_combo = ttk.Combobox(self.criteria, textvariable=self.growth_choice, state='readonly', width=26)
            self.growth_combo.pack(side='left', padx=(0, 6))
            self.growth_combo.bind('<<ComboboxSelected>>', lambda _: self.select_growth_baseline())
            button(self.criteria, t('btn.export_baseline'), self.save_baseline).pack(side='left', padx=(0, 4))
            button(self.criteria, t('btn.import_baseline'), self.load_baseline).pack(side='left')
            self.refresh_growth_baselines()
            if self.db is not None and not self.partial and self.baseline_info is None and self.growth_baselines and not self.job:
                self.root.after(60, self.auto_compare_growth)
        else:
            self.growth_combo = None
        if mode == 'plan':
            ttk.Combobox(self.criteria, textvariable=self.plan_volume, width=5, state='readonly',
                         values=[path for path, _ in self.drive_list]).pack(side='left')
            ttk.Label(self.criteria, text=t('label.target_gb')).pack(side='left', padx=5)
            ttk.Entry(self.criteria, textvariable=self.target, width=6).pack(side='left')
            button(self.criteria, t('btn.make_plan'), self.make_plan, True).pack(side='left', padx=6)
        if mode in ('large', 'all', 'downloads', 'old', 'dupes'):
            ttk.Label(self.criteria, text=t('label.show')).pack(side='left', padx=(10, 4))
            select = ttk.Combobox(self.criteria, textvariable=self.verdict_filter, state='readonly', width=14,
                                  values=[label for _, label in verdict_filter_options()])
            select.pack(side='left')
            select.bind('<<ComboboxSelected>>', lambda _: self.apply_filter())
            for advice, (color, background) in VERDICT_COLORS.items():
                tk.Label(self.criteria, text=f' ● {verdict.label(advice)} ', fg=color, bg=background, font=(font, 8, 'bold')).pack(side='left', padx=(6, 0))
        if mode == 'models':
            button(self.criteria, t('btn.model_scope'), self.model_scope, True).pack(side='left', padx=(0, 6))
            self.model_rescan_button = button(self.criteria, t('comfy.rescan'), self.rescan_models)
            self.model_rescan_button.pack(side='left', padx=(0, 6))
            select = ttk.Combobox(self.criteria, textvariable=self.model_filter, state='readonly', width=18,
                                  values=[label for _, label in model_filter_options()])
            select.pack(side='left')
            select.bind('<<ComboboxSelected>>', lambda _: self.apply_filter())
            ttk.Label(self.model_bar, text=t('kind.group_by')).pack(side='left', padx=(0, 6))
            options = dict(model_group_options())
            grouping = ttk.Combobox(self.model_bar, state='readonly', width=18, values=list(options.values()))
            grouping.set(options[self.model_group_by])
            grouping.pack(side='left')
            grouping.bind('<<ComboboxSelected>>', lambda _: self.group_models_by(
                {label: code for code, label in options.items()}[grouping.get()]))
            self.model_back_button = button(self.model_bar, t('kind.back'), lambda: self.choose_model_group(None))
            # Right of the grouping row: the footer has no room for these in a narrow window.
            self.model_clear_button = button(self.model_bar, t('btn.clear_all'), self.clear_model_ticks)
            self.model_clear_button.pack(side='right')
            self.model_select_button = button(self.model_bar, t('comfy.clean.select_unused'), self.select_unused_models)
            self.model_select_button.pack(side='right', padx=(0, 6))
            if self.model_summary is None and not self.job:
                self.root.after(150, self.auto_model_audit)
        if self.compact:
            if self.criteria.winfo_children():
                self.criteria.pack(fill='x', pady=(0, 7), before=self.table_frame)
            else:
                self.criteria.pack_forget()
        self.refresh()

    def auto_model_audit(self):
        if self.mode != 'models' or self.job or self.model_summary is not None:
            return
        self.status.set(t('status.detecting_comfy'))
        found_models, found_workflows = comfy.discover([path for path, fixed in self.drive_list if fixed])
        if found_models and found_workflows:
            self.start_model_audit(found_models, found_workflows)
        else:
            self.status.set(t('status.comfy_not_found'))

    def rescan_models(self):
        """Audit the same model and workflow folders again: only those, not the whole disk."""
        if self.job or self.cleanup_active or self.closing:
            return
        models, workflows = self.model_roots, self.workflow_roots
        if not models or not workflows:
            self.status.set(t('status.detecting_comfy'))
            models, workflows = comfy.discover([path for path, fixed in self.drive_list if fixed])
        if not models or not workflows:
            self.status.set(t('status.comfy_not_found'))
            return
        wanted = self.model_filter.get()
        self.start_model_audit(models, workflows)
        self.model_filter.set(wanted)

    def apply_filter(self):
        if self.mode == 'large' and self.minimum(variable=self.large_threshold) is None:
            return
        if self.mode == 'old' and self.old_days() is None:
            return
        self.query_text = self.search.get().strip().lower()
        self.page = 0
        self.refresh()

    def change_page(self, offset):
        self.page += offset
        self.refresh()

    def back(self):
        if self.mode == 'overview' and self.folder is not None:
            connection = self.result_db
            row = connection.execute('SELECT parent FROM folders WHERE path=?', (self.folder,)).fetchone() if connection else None
            self.folder = row['parent'] if row else None
            self.page = 0
            self.refresh()
        elif self.file_folder is not None:
            self.show('overview')
        elif self.type_filter is not None:
            self.show('types')
        elif self.age_filter is not None:
            self.show('age')

    def open_folder_files(self):
        if self.folder is not None:
            self.show('all', folder=self.folder)

    def query(self):
        mode = self.mode
        search = self.query_text
        key, descending = self.sort
        where, values = [], []
        if mode == 'issues':
            columns = [('path', t('col.path'), 450), ('reason', t('col.skip_reason'), 460)]
            query = 'SELECT path, reason FROM issues'
            if self.dupe_issues and self.job != 'scan':
                groups = ','.join('(?,?)' for _ in self.dupe_issues)
                query = f'WITH errors(path,reason) AS (VALUES {groups}) SELECT * FROM ({query} UNION ALL SELECT * FROM errors)'
                values.extend(value for path, reason in self.dupe_issues for value in (path, t('detail.compare_prefix', reason=reason)))
            if search:
                query = f'SELECT * FROM ({query}) WHERE instr(lower(path || reason), ?) > 0'
                values.append(search)
            return columns, query + ' ORDER BY path', values
        if mode == 'models':
            columns = [('name', t('col.model_name'), 270), ('status', t('col.ref_status'), 150), ('size', t('col.size'), 110),
                       ('refs', t('col.refs'), 80), ('path', t('col.folder'), 320)]
            status_code = {lbl: c for c, lbl in model_filter_options()}.get(self.model_filter.get(), 'all')
            if status_code != 'all':
                legacy = [k for k, v in comfy.LEGACY_STATUS.items() if v == status_code]
                if legacy:
                    where.append('status IN (?, ?)')
                    values.extend((status_code, legacy[0]))
                else:
                    where.append('status=?')
                    values.append(status_code)
            if search:
                where.append("instr(lower(path || ' ' || name || ' ' || workflows), ?) > 0")
                values.append(search)
            if self.model_group is not None:
                members = [entry[3] for entry in self.model_entries(self.model_rows(self.models_db, search))
                           if entry[0] == self.model_group]
                if members:
                    where.append(f'id IN ({",".join("?" * len(members))})')
                    values.extend(members)
                else:
                    self.model_group = None
            return columns, self.sorted_query('SELECT * FROM models', where, key, descending, columns, 'id'), values
        norm = self.result_db is not None and engine.is_normalized(self.result_db)
        if mode == 'overview':
            columns = [('path', t('col.folder_or_drive'), 500), ('size', t('col.total_size'), 140),
                       ('share', t('col.share'), 155), ('count', t('col.file_count'), 110)]
            if norm:
                if self.folder is None:
                    base_folders = 'SELECT path, NULL AS parent, size, count FROM folders_raw'
                    where.append('parent_id IS NULL')
                else:
                    base_folders = 'SELECT path, ? AS parent, size, count FROM folders_raw'
                    values.append(self.folder)
                    where.append('parent_id = (SELECT id FROM folders_raw WHERE path=?)')
                    values.append(self.folder)
            else:
                base_folders = 'SELECT * FROM folders'
                where.append('parent IS ?')
                values.append(self.folder)
            if search:
                where.append('instr(lower(path), ?) > 0')
                values.append(search)
            sql_key = 'size' if key in ('share', 'disk_total', 'disk_used', 'disk_free', 'disk_pct') else key
            return columns, self.sorted_query(base_folders, where, sql_key, descending, columns, 'path'), values
        cutoffs = [int((time.time() - days * engine.DAY) * 1_000_000_000) for days in (30, 90, 365)]
        bins = 'CASE WHEN mtime > ? THEN 0 WHEN mtime > ? THEN 1 WHEN mtime > ? THEN 2 ELSE 3 END'
        if mode in ('types', 'age'):
            group = 'kind' if mode == 'types' else 'age'
            label = t('col.file_type') if mode == 'types' else t('col.modified_age')
            columns = [(group, label, 530), ('size', t('col.total_size'), 165), ('count', t('col.file_count'), 130)]
            tbl = 'files_raw' if norm else 'files'
            source = tbl if mode == 'types' else f'(SELECT size, {bins} AS age FROM {tbl})'
            if mode == 'age':
                values.extend(cutoffs)
            elif search:
                cond, params = kind_search_sql(search)
                where.append(cond)
                values.extend(params)
            query = f'SELECT {group}, sum(size) AS size, count(*) AS count FROM {source}'
            query += self.where_sql(where) + f' GROUP BY {group}'
            return columns, self.sorted_query(query, [], key, descending, columns, group), values

        columns = file_columns()
        base = 'SELECT f.* FROM files f'
        if mode == 'dupes':
            base = 'SELECT f.*, d.digest, d.reclaim FROM files f JOIN duplicates d ON f.id=d.id'
            columns = [('digest', t('col.dupe_group'), 107), *columns, ('reclaim', t('col.group_reclaim'), 122)]
        elif mode == 'large':
            where.append('size >= ?')
            values.append(self.minimum(quiet=True, variable=self.large_threshold) or engine.GIB // 2)
        elif mode == 'old':
            where.append('mtime <= ?')
            values.append(int((time.time() - (self.old_days(quiet=True) or 365) * engine.DAY) * 1_000_000_000))
        elif mode == 'downloads':
            # Range scans on the indexed path column; instr() over every row took seconds.
            roots = self.download_roots()
            if norm:
                dl_conds = ' OR '.join('(path = ? OR (path >= ? AND path < ?))' for _ in roots) or '0'
                base = (f'WITH f AS MATERIALIZED (SELECT * FROM files WHERE id IN '
                        f'(SELECT id FROM files_raw WHERE folder_id IN (SELECT id FROM folders_raw WHERE {dl_conds}))) '
                        f'SELECT f.* FROM f')
                for root in roots:
                    prefix = root.rstrip(os.sep) + os.sep
                    values.extend((root, prefix, prefix[:-1] + chr(ord(os.sep) + 1)))
            else:
                ranges = ' OR '.join('(path >= ? AND path < ?)' for _ in roots) or '0'
                base = f'WITH f AS MATERIALIZED (SELECT * FROM files WHERE {ranges}) SELECT f.* FROM f'
                for root in roots:
                    prefix = root.rstrip(os.sep) + os.sep
                    values.extend((prefix, prefix[:-1] + chr(ord(os.sep) + 1)))
        elif mode == 'growth':
            base = 'SELECT f.*, g.previous, g.delta, g.change FROM files f JOIN growth g ON f.id=g.id'
            columns = [('change', t('col.change'), 95), ('delta', t('col.delta'), 110), ('previous', t('col.previous'), 100), *columns]
        elif mode == 'plan':
            base = 'SELECT f.*, p.rank, p.estimate, p.action, p.keep FROM files f JOIN plan p ON f.id=p.id'
            columns = [('rank', t('col.rank'), 70), ('action', t('col.plan_source'), 100), ('estimate', t('col.estimate_bytes'), 115), *columns]
        if self.file_folder is not None:
            if norm and mode in ('large', 'old', 'all'):
                where.append('f.id IN (SELECT id FROM files_raw WHERE folder_id = (SELECT id FROM folders_raw WHERE path=?))')
            else:
                where.append('folder=?')
            values.append(self.file_folder)
        if self.type_filter is not None:
            where.append('kind=?')
            values.append(self.type_filter)
        if self.age_filter is not None:
            where.append(f'({bins}) = ?')
            values.extend([*cutoffs, self.age_filter])
        verdict_code = {lbl: c for c, lbl in verdict_filter_options()}.get(self.verdict_filter.get(), 'all')
        if verdict_code != 'all' and mode in ('large', 'all', 'downloads', 'old', 'dupes'):
            where.append('advice IN (?, ?)')
            values.extend(verdict.db_values(verdict_code))
        if search:
            where.append('instr(lower(path), ?) > 0')
            values.append(search)
        order = 'd.reclaim DESC, d.digest, ' if mode == 'dupes' and key != 'digest' else ''
        return columns, self.sorted_query(base, where, key, descending, columns, 'f.id', order), values

    def download_roots(self):
        connection = self.result_db
        if connection is None:
            return []
        if self.job != 'scan' and self.download_cache[0] == self.scan_date:
            return self.download_cache[1]
        roots = self.find_download_roots(connection)
        if self.job != 'scan':
            self.download_cache = (self.scan_date, roots)
        return roots

    def find_download_roots(self, connection):
        """Windows Downloads, browsers' own download folders, and Download folders at the top of each drive."""
        roots, self.download_sources = [], []
        for folder, source in windows.download_folders():
            row = (connection.execute('SELECT path FROM folders WHERE path=?', (folder,)).fetchone()
                   or connection.execute('SELECT path FROM folders WHERE path=? COLLATE NOCASE', (folder,)).fetchone())
            if row and row[0] not in roots:
                roots.append(row[0])
                self.download_sources.append(f'{row[0]}（{source}）')
        if engine.is_normalized(connection):
            dl_top_sql = '''SELECT path FROM folders_raw WHERE parent_id IS NULL OR parent_id IN
                            (SELECT id FROM folders_raw WHERE parent_id IS NULL)'''
        else:
            dl_top_sql = '''SELECT path FROM folders WHERE parent IS NULL OR parent IN
                            (SELECT path FROM folders WHERE parent IS NULL)'''
        for row in connection.execute(dl_top_sql):
            if Path(row[0]).name.lower() in ('download', 'downloads', '下載') and row[0] not in roots:
                roots.append(row[0])
                self.download_sources.append(t('subtitle.downloads_root_tag', path=row[0]))
        return roots

    @staticmethod
    def where_sql(where):
        return ' WHERE ' + ' AND '.join(where) if where else ''

    def sorted_query(self, base, where, key, descending, columns, tie, prefix=''):
        key = key if any(key == column[0] for column in columns) else columns[0][0]
        return base + self.where_sql(where) + f' ORDER BY {prefix}{key} {"DESC" if descending else "ASC"}, {tie}'

    def sort_by(self, key):
        old_key, old_direction = self.sort
        desc_default = key in ('size', 'count', 'mtime', 'reclaim', 'share', 'disk_total', 'disk_used', 'disk_free', 'disk_pct')
        self.sort = (key, not old_direction if old_key == key else desc_default)
        self.page = 0
        self.refresh()

    def formatted(self, key, value, export=False):
        if key in ('size', 'reclaim', 'disk_total', 'disk_used', 'disk_free'):
            if value is None:
                return '' if export else '—'
            return value if export else pretty(value)
        if key in ('disk_pct', 'share'):
            if value is None:
                return '' if export else '—'
            return f'{value * 100:.1f}%' if export else usage_bar(value)
        if key == 'delta':
            return value if export else f'{"+" if value >= 0 else "−"}{pretty(abs(value))}'
        if key in ('previous', 'estimate'):
            return value if export else pretty(value)
        if key == 'count':
            return value if export else f'{value:,}'
        if key == 'mtime':
            return date(value)
        if key == 'digest':
            return value if export else value[:10]
        if key == 'kind':
            return verdict.type_label(value)
        if key == 'age':
            return age_labels()[value]
        if key == 'advice':
            text = verdict.label(value)
            code = verdict.normalize(value)
            return text if export else (f'● {text}' if code in VERDICT_COLORS else text)
        if key == 'status' and self.mode == 'models':
            return comfy.status_label(value)
        if key == 'change':
            return engine.growth_label(value)
        if key == 'action':
            return engine.plan_action_label(value)
        if key == 'what' and value is None:
            return ''
        if export and isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
            return "'" + value
        return value

    def render_breadcrumb(self, context):
        for child in self.breadcrumb_bar.winfo_children():
            child.destroy()
        font = ui_font()
        if self.mode == 'overview' and self.folder is not None:
            # Build clickable ancestor chain from root -> ... -> self.folder
            trail = []
            connection = self.result_db
            cur = self.folder
            seen = set()
            while cur is not None and cur not in seen:
                seen.add(cur)
                trail.append(cur)
                row = connection.execute('SELECT parent FROM folders WHERE path=?', (cur,)).fetchone() if connection else None
                cur = row['parent'] if row else None
            trail.reverse()

            def jump(target_folder):
                self.folder = target_folder
                self.page = 0
                self.refresh()

            def add_crumb(label, target_folder, is_last=False):
                if is_last:
                    tk.Label(self.breadcrumb_bar, text=label, bg=BG, fg=INK, font=(font, BODY, 'bold')).pack(side='left')
                else:
                    lbl = tk.Label(self.breadcrumb_bar, text=label, bg=BG, fg=ACCENT, font=(font, BODY), cursor='hand2')
                    lbl.pack(side='left')
                    lbl.bind('<Button-1>', lambda _, dest=target_folder: jump(dest))
                    lbl.bind('<Enter>', lambda _, w=lbl: w.configure(font=(font, BODY, 'underline')))
                    lbl.bind('<Leave>', lambda _, w=lbl: w.configure(font=(font, BODY)))

            add_crumb(t('breadcrumb.all_drives'), None, is_last=False)
            for idx, path in enumerate(trail):
                tk.Label(self.breadcrumb_bar, text=' › ', bg=BG, fg=MUTED, font=(font, BODY)).pack(side='left')
                seg = path if is_drive_root(path) else (Path(path).name or path)
                add_crumb(seg, path, is_last=(idx == len(trail) - 1))
        elif context:
            tk.Label(self.breadcrumb_bar, text=context, bg=BG, fg=MUTED, font=(font, BODY)).pack(side='left')

    def refresh(self, preserve_scroll=False):
        type_label = verdict.type_label(self.type_filter) if self.type_filter is not None else None
        context = self.folder if self.mode == 'overview' else self.file_folder or type_label
        if self.age_filter is not None:
            context = age_labels()[self.age_filter]
        self.render_breadcrumb(context)
        self.back_button.state(['!disabled'] if context is not None else ['disabled'])
        self.folder_button.state(['!disabled'] if self.mode == 'overview' and self.folder else ['disabled'])
        if self.mode == 'plan':
            if not self.keep_button.winfo_manager():
                self.keep_button.pack(side='left', padx=(0, 6))
        else:
            self.keep_button.pack_forget()
        if self.mode == 'models':
            # This page ticks unused models; it has no folders to open.
            self.folder_button.pack_forget()
            self.recycle_button.configure(command=self.remove_ticked_models, style='Primary.TButton')
            if not self.references_button.winfo_manager():
                self.references_button.pack(side='left', padx=(0, 6))
        else:
            self.references_button.pack_forget()
            if not self.folder_button.winfo_manager():
                self.folder_button.pack(side='left', after=self.recycle_button)
            self.recycle_button.configure(text=t('btn.preview_recycle'), command=self.preview, style='TButton')
        subtitle = modes()[self.mode][1]
        if self.mode == 'growth' and self.baseline_info and self.job != 'scan':
            captured, _, grown, smaller = self.baseline_info
            subtitle = t('subtitle.growth', date=date(captured), grown=pretty(grown), smaller=pretty(-smaller))
        elif self.mode == 'plan':
            if self.plan_info and self.job != 'scan':
                volume, target, total, _, _ = self.plan_info
                gap = t('subtitle.plan_gap', gap=pretty(target - total)) if total < target else t('subtitle.plan_met')
                subtitle = t('subtitle.plan', volume=volume, target=pretty(target), total=pretty(total), gap=gap)
            elif not self.dupe_summary:
                subtitle = t('subtitle.plan_no_dupes')
        elif self.mode == 'downloads' and self.result_db is not None:
            self.download_roots()
            sources = ', '.join(getattr(self, 'download_sources', [])) or t('subtitle.downloads_none')
            subtitle = t('subtitle.downloads', sources=sources)
        elif self.mode == 'models' and self.model_summary:
            models, workflows, missing, skipped, _ = self.model_summary
            subtitle = t('subtitle.models', models=models, workflows=workflows, missing=missing, skipped=skipped)
        self.subtitle.configure(text=subtitle)
        connection = self.models_db if self.mode == 'models' else self.result_db
        for widget in (self.compare_button, self.export_button):
            widget.state(['!disabled'] if connection is not None and not self.job else ['disabled'])
        columns, statement, values = self.query()
        chart_data = []
        rows = []
        if connection is not None and self.mode != 'models':
            self.load_view(columns, statement, values, preserve_scroll)
            return
        if connection is not None:
            rows = connection.execute(statement + ' LIMIT ? OFFSET ?', (*values, PAGE + 1, self.page * PAGE)).fetchall()
        self.render_view(columns, rows, chart_data, preserve_scroll,
                         self.page_label(connection, statement, values) if connection is not None and (rows or self.page) else '')
        if self.mode == 'models':
            viz_payload = self.compute_viz(self.models_db, 'models', self.viz_context('models'))
            self.render_viz('models', viz_payload)
        elif self.mode in VIZ_MODES:
            self.render_viz(self.mode, None)

    def load_view(self, columns, statement, values, preserve_scroll):
        """Run the page query on a worker thread so the window never freezes on multi-million-row tables."""
        self.view_token += 1
        token = self.view_token
        if self.view_connection is not None:
            try:
                self.view_connection.interrupt()  # a newer click wins over a query still running
            except sqlite3.Error:
                pass  # it finished and closed in the meantime
        if not preserve_scroll:
            self.table.delete(*self.table.get_children())
            self.rows.clear()
            self.table['columns'] = [key for key, _, _ in columns]
            for key, label, width in columns:
                self.table.heading(key, text=label, anchor='w')
                self.table.column(key, width=px(self.root, width), anchor='w')
            self.table.insert('', 'end', values=[t('label.loading'), *([''] * (len(columns) - 1))])
            self.page_text.set(t('label.loading'))
            self.detail.set('')
        db_path = self.active_database_path
        if db_path is None:
            return
        uri = db_path.resolve().as_uri() + '?mode=ro'
        mode, folder, page = self.mode, self.folder, self.page
        is_preview = (self.job == 'scan' and self.preview_db is not None)
        count_key = (statement, tuple(values), self.scan_date, self.count, is_preview)
        cached = self.page_count[1] if self.page_count[0] == count_key else None
        viz_ctx = self.viz_context(mode) if mode in VIZ_MODES else None
        viz_key = (mode, viz_ctx, self.scan_date, self.count, self.total, is_preview,
                   self.dupe_summary, self.baseline_info, self.plan_info) if mode in VIZ_MODES else None
        viz_hit = viz_key is not None and self.viz_cache is not None and self.viz_cache[0] == viz_key
        if viz_hit:
            self.render_viz(mode, self.viz_cache[1])
        else:
            self.pending_viz_key = (token, viz_key)

        def work():
            connection = engine.connect(uri)
            self.view_connection = connection
            try:
                rows = connection.execute(statement + ' LIMIT ? OFFSET ?', (*values, PAGE + 1, page * PAGE)).fetchall()
                if mode == 'overview':
                    if engine.is_normalized(connection):
                        if folder is None:
                            chart = connection.execute(
                                'SELECT path, NULL AS parent, size, count FROM folders_raw WHERE parent_id IS NULL AND size > 0 ORDER BY size DESC LIMIT 24'
                            ).fetchall()
                        else:
                            chart = connection.execute(
                                'SELECT path, ? AS parent, size, count FROM folders_raw WHERE parent_id = (SELECT id FROM folders_raw WHERE path=?) AND size > 0 ORDER BY size DESC LIMIT 24',
                                (folder, folder),
                            ).fetchall()
                    else:
                        chart = connection.execute(
                            'SELECT * FROM folders WHERE parent IS ? AND size > 0 ORDER BY size DESC LIMIT 24',
                            (folder,),
                        ).fetchall()
                else:
                    chart = []
                self.events.put(('view', (token, columns, rows, chart, preserve_scroll)))
                if cached is None and (rows or page):
                    total = connection.execute(f'SELECT count(*) FROM ({statement})', values).fetchone()[0]
                    self.events.put(('count', (token, count_key, total)))
                if mode in VIZ_MODES and not viz_hit:
                    viz_payload = self.compute_viz(connection, mode, viz_ctx)
                    self.events.put(('viz', (token, mode, viz_payload)))
            except sqlite3.Error:
                pass  # interrupted by a newer view, or the index was replaced by a new scan
            finally:
                if self.view_connection is connection:
                    self.view_connection = None
                connection.close()

        self.loading_count = cached is None
        threading.Thread(target=work, daemon=True).start()

    def viz_context(self, mode):
        """Snapshot filter parameters on the main thread for thread-safe chart queries."""
        preview = self.preview_stats if (self.job == 'scan' and self.preview_db is not None) else None
        if mode == 'types':
            return ('types', self.query_text, preview)
        if mode == 'age':
            cutoffs = tuple(int((time.time() - days * engine.DAY) * 1_000_000_000) for days in (30, 90, 365))
            return ('age', cutoffs, preview)
        if mode == 'models':
            return ('models', self.query_text)
        if mode in ('large', 'dupes', 'downloads', 'old', 'all'):
            cutoffs = (tuple(int((time.time() - days * engine.DAY) * 1_000_000_000) for days in (30, 90, 365))
                       if self.age_filter is not None else ())
            large_min = (self.minimum(quiet=True, variable=self.large_threshold) or engine.GIB // 2) if mode == 'large' else None
            old_cutoff = int((time.time() - (self.old_days(quiet=True) or 365) * engine.DAY) * 1_000_000_000) if mode == 'old' else None
            dl_roots = tuple(self.download_roots()) if mode == 'downloads' else ()
            return (mode, self.query_text, self.file_folder, self.type_filter, self.age_filter,
                    cutoffs, large_min, old_cutoff, dl_roots, preview)
        if mode == 'growth':
            return ('growth',)
        if mode == 'plan':
            return ('plan', self.plan_info is not None)
        return (mode,)

    def compute_viz(self, connection, mode, ctx):
        """Run lightweight chart aggregate queries (safe on worker or main thread)."""
        if connection is None:
            return None
        norm = engine.is_normalized(connection)
        if mode == 'types':
            _, search, preview = ctx
            if preview is not None and not search:
                return ([tuple(item) for item in preview.get('by_kind', ())], int(preview.get('total', 0)))
            if search:
                cond, params = kind_search_sql(search)
                where = f' WHERE {cond}'
            else:
                where, params = '', ()
            tbl = 'files_raw' if norm else 'files'
            rows = [(r['kind'], r['size'] or 0, r['count']) for r in connection.execute(
                f'SELECT kind, coalesce(sum(size), 0) AS size, count(*) AS count FROM {tbl}{where} GROUP BY kind ORDER BY size DESC LIMIT 8',
                params,
            ).fetchall()]
            total = connection.execute(f'SELECT coalesce(sum(size), 0) FROM {tbl}{where}', params).fetchone()[0]
            return rows, total
        if mode == 'age':
            _, cutoffs, preview = ctx
            if preview is not None:
                return {idx: (int(pair[0]), int(pair[1])) for idx, pair in enumerate(preview.get('by_age', ()))}
            tbl = 'files_raw' if norm else 'files'
            bins = 'CASE WHEN mtime > ? THEN 0 WHEN mtime > ? THEN 1 WHEN mtime > ? THEN 2 ELSE 3 END'
            rows = connection.execute(
                f'SELECT age, coalesce(sum(size), 0) AS size, count(*) AS count FROM (SELECT size, {bins} AS age FROM {tbl}) GROUP BY age',
                cutoffs,
            ).fetchall()
            return {r['age']: (r['size'] or 0, r['count']) for r in rows}
        if mode == 'models':
            _, search = ctx
            return self.model_rows(connection, search)
        if mode in ('large', 'dupes', 'downloads', 'old', 'all'):
            _, search, file_folder, type_filter, age_filter, cutoffs, large_min, old_cutoff, dl_roots, preview = ctx
            if (preview is not None and mode == 'all' and not search and file_folder is None
                    and type_filter is None and age_filter is None):
                by_adv = preview.get('by_advice') or {}
                return {k: (int(v[0]), int(v[1])) for k, v in by_adv.items()}
            where, values = [], []
            use_raw = norm and not search
            ftbl = 'files_raw' if use_raw else 'files'
            if mode == 'dupes':
                prefix_sql = f'SELECT f.advice, coalesce(sum(f.size), 0) AS size, count(*) AS count FROM {ftbl} f JOIN duplicates d ON f.id=d.id'
            elif mode == 'downloads':
                if use_raw:
                    dl_conds = ' OR '.join('(path = ? OR (path >= ? AND path < ?))' for _ in dl_roots) or '0'
                    prefix_sql = f'SELECT f.advice, coalesce(sum(f.size), 0) AS size, count(*) AS count FROM files_raw f'
                    where.append(f'f.folder_id IN (SELECT id FROM folders_raw WHERE {dl_conds})')
                    for root in dl_roots:
                        prefix = root.rstrip(os.sep) + os.sep
                        values.extend((root, prefix, prefix[:-1] + chr(ord(os.sep) + 1)))
                else:
                    ranges = ' OR '.join('(path >= ? AND path < ?)' for _ in dl_roots) or '0'
                    prefix_sql = (f'WITH f AS MATERIALIZED (SELECT * FROM files WHERE {ranges}) '
                                  'SELECT f.advice, coalesce(sum(f.size), 0) AS size, count(*) AS count FROM f')
                    for root in dl_roots:
                        prefix = root.rstrip(os.sep) + os.sep
                        values.extend((prefix, prefix[:-1] + chr(ord(os.sep) + 1)))
            else:
                prefix_sql = f'SELECT f.advice, coalesce(sum(f.size), 0) AS size, count(*) AS count FROM {ftbl} f'
                if mode == 'large':
                    where.append('f.size >= ?')
                    values.append(large_min)
                elif mode == 'old':
                    where.append('f.mtime <= ?')
                    values.append(old_cutoff)
            if file_folder is not None:
                if use_raw:
                    where.append('f.folder_id = (SELECT id FROM folders_raw WHERE path=?)')
                else:
                    where.append('f.folder=?')
                values.append(file_folder)
            if type_filter is not None:
                where.append('f.kind=?')
                values.append(type_filter)
            if age_filter is not None:
                bins = 'CASE WHEN f.mtime > ? THEN 0 WHEN f.mtime > ? THEN 1 WHEN f.mtime > ? THEN 2 ELSE 3 END'
                where.append(f'({bins}) = ?')
                values.extend([*cutoffs, age_filter])
            if search:
                where.append('instr(lower(f.path), ?) > 0')
                values.append(search)
            rows = connection.execute(prefix_sql + self.where_sql(where) + ' GROUP BY f.advice', values).fetchall()
            totals = {verdict.GREEN: [0, 0], verdict.AMBER: [0, 0], verdict.RED: [0, 0]}
            for r in rows:
                code = verdict.normalize(r['advice'])
                if code in totals:
                    totals[code][0] += r['size'] or 0
                    totals[code][1] += r['count']
            return {k: (v[0], v[1]) for k, v in totals.items()}
        if mode == 'growth':
            rows = connection.execute(
                'SELECT f.name, f.path, g.delta, g.previous, f.size FROM files f JOIN growth g ON f.id=g.id ORDER BY abs(g.delta) DESC LIMIT 8'
            ).fetchall()
            return [(r['name'], r['path'], r['delta'], r['previous'], r['size']) for r in rows]
        if mode == 'plan':
            _, has_plan = ctx
            if not has_plan:
                return None
            rows = connection.execute(
                'SELECT action, coalesce(sum(estimate), 0) AS est, count(*) AS cnt FROM plan GROUP BY action'
            ).fetchall()
            return [(r['action'], r['est'] or 0, r['cnt']) for r in rows]
        return None

    def render_viz(self, mode, payload):
        """Render the analysis page chart onto self.viz_chart (main thread)."""
        if mode == 'types':
            rows, total = payload if payload is not None else ([], 0)
            items = []
            for i, (kind, size, count) in enumerate(rows):
                label = verdict.type_label(kind)
                pct = (size / total * 100.0) if total else 0.0
                items.append({
                    'key': kind,
                    'label': label,
                    'value': size,
                    'value_text': f'{pretty(size)} ({pct:.1f}%)',
                    'color': charts.PALETTE[i % len(charts.PALETTE)],
                    'tooltip': t('chart.types_tip', kind=label, size=pretty(size), pct=pct, count=count),
                })
            self.viz_chart.set_bars(
                t('chart.types_title'),
                items,
                right_text=t('chart.total_tag', total=pretty(total)) if total else '',
                max_items=8,
                on_click=lambda kind: self.show('all', kind=kind),
                empty_text=t('chart.no_data'),
                compact=self.compact or self.short_window,
            )
            return
        if mode == 'age':
            labels = age_labels()
            items = []
            if payload and any(cnt > 0 for _, cnt in payload.values()):
                total = sum(sz for sz, _ in payload.values())
                for idx in range(4):
                    sz, cnt = payload.get(idx, (0, 0))
                    pct = (sz / total * 100.0) if total else 0.0
                    items.append({
                        'key': idx,
                        'label': labels[idx],
                        'value': sz,
                        'value_text': f'{pretty(sz)} ({pct:.1f}%)',
                        'color': charts.AGE_COLORS[idx],
                        'tooltip': t('chart.age_tip', label=labels[idx], size=pretty(sz), pct=pct, count=cnt),
                    })
            else:
                total = 0
            self.viz_chart.set_bars(
                t('chart.age_title'),
                items,
                right_text=t('chart.total_tag', total=pretty(total)) if total else '',
                max_items=4,
                on_click=lambda age: self.show('all', age=age),
                empty_text=t('chart.no_data'),
                compact=self.compact or self.short_window,
            )
            return
        if mode == 'models':
            if self.model_group_by != 'status':
                self.render_model_map(payload or [])
                return
            self.model_back_button.pack_forget()
            totals = {}
            for row in payload or []:
                code = comfy.normalize_status(row['status'])
                prev_sz, prev_cnt = totals.get(code, (0, 0))
                totals[code] = (prev_sz + (row['size'] or 0), prev_cnt + 1)
            total = sum(sz for sz, _ in totals.values())
            current = {lbl: c for c, lbl in model_filter_options()}.get(self.model_filter.get(), 'all')
            order = (comfy.STATUS_UNUSED, comfy.STATUS_AMBIGUOUS, comfy.STATUS_NO_WORKFLOWS,
                     comfy.STATUS_MISSING, comfy.STATUS_DIRECT)
            segments = []
            for code in order:
                sz, cnt = totals.get(code, (0, 0))
                if cnt <= 0:
                    continue
                pct = (sz / total * 100.0) if total else 0.0
                status_text = comfy.status_label(code)
                segments.append({
                    'key': code,
                    'label': f'{status_text} ({pretty(sz)})',
                    'value': sz,
                    'color': charts.VERDICT_COLORS[MODEL_COLORS[code]],
                    'active': current == code,
                    'tooltip': t('chart.models_tip', status=status_text, size=pretty(sz), count=cnt, pct=pct),
                })
            self.viz_chart.set_stacked(
                t('chart.models_title'),
                segments,
                total=total,
                right_text=t('chart.total_tag', total=pretty(total)) if total else '',
                height=76,
                on_click=self.toggle_model_filter,
                empty_text=t('chart.no_data'),
            )
            return
        if mode in ('large', 'dupes', 'downloads', 'old', 'all'):
            totals = payload or {}
            total = sum(sz for sz, _ in totals.values())
            current = {lbl: c for c, lbl in verdict_filter_options()}.get(self.verdict_filter.get(), 'all')
            segments = []
            if total > 0:
                for code in (verdict.GREEN, verdict.AMBER, verdict.RED):
                    sz, cnt = totals.get(code, (0, 0))
                    pct = (sz / total * 100.0) if total else 0.0
                    lbl = verdict.label(code)
                    segments.append({
                        'key': code,
                        'label': f'{lbl} ({pretty(sz)})',
                        'value': sz,
                        'color': charts.VERDICT_COLORS[code],
                        'active': current == code,
                        'tooltip': t('chart.verdict_tip', label=lbl, size=pretty(sz), count=cnt, pct=pct),
                    })
            self.viz_chart.set_stacked(
                t('chart.verdict_title'),
                segments,
                total=total,
                right_text=t('chart.total_tag', total=pretty(total)) if total else '',
                height=74,
                on_click=self.toggle_verdict_filter,
                empty_text=t('chart.no_data'),
            )
            return
        if mode == 'growth':
            rows = payload or []
            items = []
            for name, path, delta, prev, size in rows:
                value_text = f'{"+" if delta >= 0 else "−"}{pretty(abs(delta))}'
                items.append({
                    'key': name,
                    'label': name,
                    'delta': delta,
                    'value_text': value_text,
                    'tooltip': t('chart.growth_tip', name=name, delta=value_text,
                                 prev=pretty(prev), now=pretty(size), path=path),
                })
            right_text = ''
            if self.baseline_info and self.job != 'scan':
                _, _, grown, smaller = self.baseline_info
                right_text = t('chart.growth_right', grown=pretty(grown), smaller=pretty(-smaller))
            self.viz_chart.set_diverging(
                t('chart.growth_title'),
                items,
                right_text=right_text,
                max_items=8,
                on_click=self.on_growth_chart_click,
                empty_text=t('chart.growth_empty'),
            )
            return
        if mode == 'plan':
            if self.plan_info is None or payload is None:
                self.viz_chart.set_gauge(t('chart.plan_empty_title'), [], 0, empty_text=t('chart.plan_empty'))
                return
            volume, target, total, _, _ = self.plan_info
            grouped = {}
            for action, est, cnt in payload:
                canon = ('deletable' if action in ('deletable', '可刪除')
                         else 'duplicate' if action in ('duplicate', '重複副本') else action)
                prev_est, prev_cnt = grouped.get(canon, (0, 0))
                grouped[canon] = (prev_est + est, prev_cnt + cnt)
            order = ['deletable', 'duplicate', *[k for k in grouped if k not in ('deletable', 'duplicate')]]
            denom = max(target, sum(est for est, _ in grouped.values()))
            segments = []
            for idx, canon in enumerate(order):
                if canon not in grouped:
                    continue
                est, cnt = grouped[canon]
                if est <= 0 and cnt <= 0:
                    continue
                color = (
                    charts.VERDICT_COLORS['green'] if canon == 'deletable'
                    else charts.ACCENT if canon == 'duplicate'
                    else charts.PALETTE[idx % len(charts.PALETTE)]
                )
                action_label = engine.plan_action_label(canon)
                pct = (est / denom * 100.0) if denom else 0.0
                segments.append({
                    'key': canon,
                    'label': f'{action_label} ({pretty(est)})',
                    'value': est,
                    'color': color,
                    'tooltip': t('chart.plan_tip', action=action_label, size=pretty(est), count=cnt, pct=pct),
                })
            pct_done = (total / target * 100.0) if target else 0.0
            self.viz_chart.set_gauge(
                t('chart.plan_title', volume=volume),
                segments,
                target,
                right_text=t('chart.plan_right', total=pretty(total), target=pretty(target), pct=pct_done),
                empty_text=t('chart.plan_empty'),
            )

    def toggle_model_filter(self, code):
        opts = dict(model_filter_options())
        current = {lbl: c for c, lbl in model_filter_options()}.get(self.model_filter.get(), 'all')
        next_code = 'all' if current == code else code
        self.model_filter.set(opts.get(next_code, opts['all']))
        self.apply_filter()

    @staticmethod
    def model_rows(connection, search):
        statement = 'SELECT id, name, path, status, size FROM models'
        if search:
            return connection.execute(
                statement + " WHERE instr(lower(path || ' ' || name || ' ' || workflows), ?) > 0", (search,)).fetchall()
        return connection.execute(statement).fetchall()

    def model_entries(self, rows):
        """(group, name, size, id) for each file on disk that passes the status filter."""
        wanted = {lbl: c for c, lbl in model_filter_options()}.get(self.model_filter.get(), 'all')
        entries = []
        for row in rows:
            status = comfy.normalize_status(row['status'])
            # A missing reference has no file: its path is the workflow that named it.
            if status == comfy.STATUS_MISSING or wanted not in ('all', status):
                continue
            group = (modelmap.family(row['name'], row['path']) if self.model_group_by == 'family'
                     else modelmap.comfy_kind(row['name'], row['path']))
            entries.append((group, row['name'], row['size'] or 0, row['id']))
        return entries

    def model_group_label(self, code):
        return modelmap.family_label(code) if self.model_group_by == 'family' else modelmap.kind_label(code)

    def render_model_map(self, rows):
        entries = self.model_entries(rows)
        tiles = modelmap.group_tiles(self.model_group_by, entries, self.model_group_label, pretty)
        title = t('kind.chart_title')
        members = [entry for entry in entries if entry[0] == self.model_group]
        if self.model_group is not None and members:
            codes = [tile['key'][1] for tile in tiles]
            tiles = modelmap.model_tiles(
                members, modelmap.color_for(self.model_group_by, self.model_group, codes), pretty)
            title = t('kind.chart_group_title', group=self.model_group_label(self.model_group))
            entries = members
            self.model_back_button.pack(side='left', padx=(6, 0))
        else:
            self.model_back_button.pack_forget()
        total = sum(entry[2] for entry in entries)
        self.viz_chart.set_treemap(
            title, tiles, right_text=t('chart.total_tag', total=pretty(total)) if total else '',
            # This page also carries the disk scan header, so its map shrinks sooner.
            height=110 if self.compact or modelmap.map_height(self.root) < 220 else 200,
            on_click=self.on_model_map_click, empty_text=t('chart.no_data'))

    def group_models_by(self, code):
        self.model_group_by = code
        self.viz_chart.clear()
        self.choose_model_group(None)

    def choose_model_group(self, group):
        self.model_group = group
        self.apply_filter()

    def on_model_map_click(self, key):
        what, value = key
        if what == 'group':
            self.choose_model_group(value)
            return
        for iid, row in self.rows.items():
            if row['id'] == value:
                self.table.selection_set(iid)
                self.table.focus(iid)
                self.table.see(iid)
                break

    def toggle_verdict_filter(self, code):
        opts = dict(verdict_filter_options())
        current = {lbl: c for c, lbl in verdict_filter_options()}.get(self.verdict_filter.get(), 'all')
        next_code = 'all' if current == code else code
        self.verdict_filter.set(opts.get(next_code, opts['all']))
        self.apply_filter()

    def on_growth_chart_click(self, name):
        self.search.set(name)
        self.apply_filter()

    def drive_display_name(self, path):
        label = self.volume_labels.get(path) or ''
        return f'{path} ({label})' if label else path

    def drive_metrics(self, path):
        try:
            usage = shutil.disk_usage(path)
            pct = usage.used / usage.total if usage.total else 0.0
            return usage.total, usage.used, usage.free, pct
        except OSError:
            return None, None, None, None

    def render_view(self, columns, rows, chart_data, preserve_scroll, page_label):
        if (preserve_scroll and rows[:PAGE] == list(self.rows.values()) and chart_data == self.chart_data
                and (len(rows) > PAGE) == self.next_button.instate(['!disabled'])):
            return
        horizontal, vertical = self.table.xview()[0], self.table.yview()[0]
        self.table.delete(*self.table.get_children())
        self.rows.clear()

        display_rows = list(rows[:PAGE])
        is_drive_overview = (
            self.mode == 'overview' and self.folder is None and display_rows
            and all(is_drive_root(row['path']) for row in display_rows)
        )
        parent_total = 0
        if is_drive_overview:
            columns = [
                ('path', t('col.folder_or_drive'), 210),
                ('disk_total', t('col.disk_total'), 115),
                ('disk_used', t('col.disk_used'), 115),
                ('disk_free', t('col.disk_free'), 115),
                ('disk_pct', t('col.disk_usage'), 165),
                ('size', t('col.scanned_size'), 120),
                ('count', t('col.file_count'), 100),
            ]
            enriched = []
            for row in display_rows:
                item = dict(row)
                d_total, d_used, d_free, d_pct = self.drive_metrics(row['path'])
                item['disk_total'] = d_total
                item['disk_used'] = d_used
                item['disk_free'] = d_free
                item['disk_pct'] = d_pct
                enriched.append(item)
            sort_key, sort_desc = self.sort
            if sort_key in ('disk_total', 'disk_used', 'disk_free', 'disk_pct'):
                enriched.sort(key=lambda r: (r[sort_key] is None, r[sort_key] or 0), reverse=sort_desc)
            display_rows = enriched
        elif self.mode == 'overview' and display_rows:
            if self.folder is not None and self.result_db is not None:
                try:
                    tbl = 'folders_raw' if engine.is_normalized(self.result_db) else 'folders'
                    parent_row = self.result_db.execute(f'SELECT size FROM {tbl} WHERE path=?', (self.folder,)).fetchone()
                    parent_total = parent_row['size'] if parent_row and parent_row['size'] else 0
                except sqlite3.Error:
                    parent_total = 0
            if not parent_total:
                parent_total = sum(row['size'] for row in display_rows) or 1

        self.table['columns'] = [key for key, _, _ in columns]
        right_aligned = {'size', 'count', 'reclaim', 'disk_total', 'disk_used', 'disk_free'}
        for key, label, width in columns:
            arrow = (' ▼' if self.sort[1] else ' ▲') if key == self.sort[0] and self.mode != 'issues' else ''
            command = (lambda field=key: self.sort_by(field)) if self.mode != 'issues' else ''
            self.table.heading(key, text=label + arrow, anchor='w', command=command)
            self.table.column(key, width=px(self.root, width), minwidth=px(self.root, 60),
                              stretch=key in {'path', 'folder', 'reason'},
                              anchor='e' if key in right_aligned else 'w')
        for index, row in enumerate(display_rows):
            tags = ('stripe',) if index % 2 else ()
            if 'advice' in row.keys():
                code = verdict.normalize(row['advice'])
                if code in VERDICT_COLORS:
                    tags = (code,)
            elif self.mode == 'models':
                status_code = comfy.normalize_status(row['status'])
                if status_code in MODEL_COLORS:
                    tags = (MODEL_COLORS[status_code],)
            values = []
            for key, _, _ in columns:
                if key == 'share':
                    val = (row['size'] / parent_total) if parent_total else 0.0
                    values.append(self.formatted(key, val))
                elif key == 'path' and is_drive_overview:
                    values.append(self.drive_display_name(row['path']))
                else:
                    values.append(self.formatted(key, row[key]))
            if self.mode == 'models':
                values[0] = self.model_tick_text(row)
            iid = self.table.insert('', 'end', values=values, tags=tags)
            self.rows[iid] = row
        self.table.yview_moveto(vertical if preserve_scroll else 0)
        if preserve_scroll:
            self.table.xview_moveto(horizontal)
        self.next_button.state(['!disabled'] if len(rows) > PAGE else ['disabled'])
        self.prev_button.state(['!disabled'] if self.page else ['disabled'])
        self.page_text.set(page_label)
        self.chart_data = chart_data
        self.chart_parent_total = parent_total if self.mode == 'overview' else 0
        self.draw_chart()
        if not rows:
            empty = t('empty.no_scan') if self.db is None else t('empty.no_match')
            if self.job == 'scan' and self.mode != 'models':
                empty = t('empty.scanning')
            elif self.mode == 'dupes' and self.db is not None and self.dupe_summary is None:
                empty = t('empty.dupes')
            elif self.mode == 'models' and self.model_summary is None:
                empty = t('empty.models')
            elif self.mode == 'growth' and self.db is not None:
                if self.partial:
                    empty = t('empty.growth_partial')
                elif not self.growth_baselines and self.baseline_info is None:
                    empty = t('empty.growth_first')
                elif self.baseline_info is not None:
                    empty = t('empty.growth_same')
            self.empty_text = empty
        self.describe_selection()

    def page_label(self, connection, statement, values, live=False):
        """'3 / 100 pages'. The total is counted once per query, with a time limit on huge filters."""
        key = (statement, tuple(values), self.scan_date, self.count)
        if self.page_count[0] != key or live:
            total = None
            deadline = time.monotonic() + (0.05 if live else 1.5)
            connection.set_progress_handler(lambda: time.monotonic() >= deadline, 10000)
            try:
                total = connection.execute(f'SELECT count(*) FROM ({statement})', values).fetchone()[0]
            except sqlite3.OperationalError:
                total = None
            finally:
                connection.set_progress_handler(None, 0)
            self.page_count = (key, total)
        return self.count_label(self.page_count[1])

    def count_label(self, total):
        if total is None:
            return t('page.simple', page=self.page + 1)
        pages = max(1, math.ceil(total / PAGE))
        return t('page.full', page=self.page + 1, pages=pages, total=total)

    def draw_chart(self):
        font = ui_font()
        unit = lambda size: px(self.root, size)
        self.chart.delete('all')
        self.chart_paths.clear()
        self.chart_tooltips.clear()
        self.chart_tile_colors.clear()
        self.chart_special_actions.clear()
        self.chart_hover_tag = None
        self.hide_chart_tooltip()

        is_drive_overview = (
            self.mode == 'overview' and self.folder is None and self.chart_data
            and all(is_drive_root(row['path']) for row in self.chart_data)
        )
        if is_drive_overview:
            self.draw_drive_chart(font, unit)
            return

        base, tall = (84, 220) if self.short_window else (150, 330) if self.compact else (190, 400)
        target_h = unit(tall if self.chart_expanded else base)
        if int(self.chart.cget('height')) != target_h:
            self.chart.configure(height=target_h)
        self.chart.create_text(unit(12), unit(9), text=t('chart.title'), anchor='nw', fill=MUTED, font=(font, 9))
        canvas_w = self.chart.winfo_width()
        toggle = self.chart.create_text(canvas_w - unit(16), unit(8), anchor='ne', fill=ACCENT, font=(font, 8, 'bold'),
                                        text=t('chart.collapse') if self.chart_expanded else t('chart.expand'),
                                        tags=('chart_toggle',))
        box = self.chart.bbox(toggle)
        if box:
            pill = self.chart.create_rectangle(box[0] - unit(8), box[1] - unit(2), box[2] + unit(8), box[3] + unit(2),
                                               fill=PALE, outline=PALE, tags=('chart_toggle', 'chart_toggle_box'))
            self.chart.tag_lower(pill, toggle)
            self.chart_paths['chart_toggle'] = None
        if not self.chart_data:
            return
        width = canvas_w - unit(12)
        height = target_h - unit(36)
        if width < unit(60) or height < unit(18):
            return
        rows = sorted((row for row in self.chart_data if row['size'] > 0), key=lambda row: row['size'], reverse=True)
        if not rows:
            return
        shown_sum = sum(row['size'] for row in rows)
        # Same denominator as the table's share column, so tile and row percentages agree.
        level_total = max(self.chart_parent_total, shown_sum) or 1
        tiles = [
            {
                'path': row['path'],
                'size': row['size'],
                'count': row['count'],
                'label': Path(row['path']).name or row['path'],
                'color': charts.PALETTE[idx % len(charts.PALETTE)],
                'special': None,
            }
            for idx, row in enumerate(rows)
        ]
        remainder = max(0, level_total - shown_sum)
        if self.folder is not None and remainder > 0 and remainder / level_total >= 0.01:
            tiles.append({
                'path': None,
                'size': remainder,
                'count': 0,
                'label': t('chart.direct_and_other'),
                'color': '#8d8299',
                'special': ('direct_files', self.folder),
            })
            tiles.sort(key=lambda item: item['size'], reverse=True)
        rects = charts.squarify([item['size'] for item in tiles], unit(6), unit(30), width, height)
        for index, (item, (x, y, w, h)) in enumerate(zip(tiles, rects)):
            if w <= 0 or h <= 0:
                continue
            tag = f'tile{index}'
            pct = item['size'] / level_total * 100
            label = item['label']
            if item['special'] is not None:
                self.chart_special_actions[tag] = item['special']
                self.chart_paths[tag] = None
                self.chart_tooltips[tag] = f"{label}\n{pretty(item['size'])} ({pct:.1f}%)"
            else:
                self.chart_paths[tag] = item['path']
                self.chart_tooltips[tag] = t('chart.tooltip_folder', name=label, size=pretty(item['size']),
                                             pct=pct, count=item['count'])
            self.chart_tile_colors[tag] = item['color']
            charts.paint_tile(self.chart, x, y, x + w, y + h, color=item['color'],
                              title=label, subtitle=f'{pretty(item["size"])} · {pct:.1f}%', tag=tag, font=font,
                              scale=unit)

    def draw_drive_chart(self, font, unit):
        drives_info = []
        for row in self.chart_data:
            d_total, d_used, d_free, d_pct = self.drive_metrics(row['path'])
            if d_total:
                drives_info.append((row, d_total, d_used, d_free, d_pct))
        if not drives_info:
            return
        drives_info.sort(key=lambda item: item[0]['path'].upper())
        row_h = unit(50 if self.short_window else 56)
        header_h = unit(30)
        legend_h = unit(24)
        desired_h = min(unit(310), header_h + len(drives_info) * row_h + legend_h + unit(6))
        if int(self.chart.cget('height')) != desired_h:
            self.chart.configure(height=desired_h)

        self.chart.create_text(unit(12), unit(9), text=t('chart.drives_title'), anchor='nw', fill=MUTED, font=(font, 9))
        canvas_w = self.chart.winfo_width()
        if canvas_w < unit(140):
            return

        max_total = max(item[1] for item in drives_info)
        pad_x = unit(14)
        max_bar_w = max(unit(100), canvas_w - pad_x * 2)
        bar_h = unit(16 if self.short_window else 18)

        for index, (row, d_total, d_used, d_free, d_pct) in enumerate(drives_info):
            tag = f'drive{index}'
            self.chart_paths[tag] = row['path']
            name = self.drive_display_name(row['path'])
            scanned = row['size']
            self.chart_tooltips[tag] = t(
                'chart.tooltip_drive',
                name=name,
                total=pretty(d_total),
                used=pretty(d_used),
                pct=d_pct * 100,
                free=pretty(d_free),
                scanned=pretty(scanned),
                count=row['count'],
            )
            y0 = header_h + index * row_h
            # Hoverable row hit area
            self.chart.create_rectangle(
                unit(6), y0, canvas_w - unit(6), y0 + row_h - unit(4),
                fill=PANEL, outline='', tags=(tag, f'{tag}_bg')
            )
            # Top label row: drive name on left, capacity breakdown on right
            self.chart.create_text(pad_x, y0 + unit(5), text=name, anchor='nw', fill=INK,
                                   font=(font, 9, 'bold'), tags=(tag,))
            stats_color = usage_color(d_pct) if d_pct >= 0.75 else MUTED
            stats_text = t('chart.drive_stats', used=pretty(d_used), pct=d_pct * 100,
                           free=pretty(d_free), total=pretty(d_total))
            self.chart.create_text(canvas_w - pad_x, y0 + unit(5), text=stats_text, anchor='ne',
                                   fill=stats_color, font=(font, 9), tags=(tag,))

            # Proportional track width relative to largest drive (floor 28% so small drives remain legible)
            scale = max(0.28, d_total / max_total)
            track_w = max_bar_w * scale
            bar_y0 = y0 + unit(26)
            bar_y1 = bar_y0 + bar_h

            # Free space track
            self.chart.create_rectangle(pad_x, bar_y0, pad_x + track_w, bar_y1,
                                        fill='#ede8f2', outline='#d5cbe0', width=1, tags=(tag,))
            # Total used segment (system / unscanned portion peeks out past scanned)
            used_w = track_w * min(1.0, d_used / d_total)
            if used_w > 1:
                self.chart.create_rectangle(pad_x, bar_y0, pad_x + used_w, bar_y1,
                                            fill='#c7bdd4', outline='', tags=(tag,))
            # Scanned files segment
            scanned_w = track_w * min(1.0, min(scanned, d_used) / d_total)
            if scanned_w > 1:
                self.chart.create_rectangle(pad_x, bar_y0, pad_x + scanned_w, bar_y1,
                                            fill=usage_color(d_pct), outline='', tags=(tag,))
            # Subtle inner percentage label inside bar if wide enough
            if scanned_w > unit(56):
                self.chart.create_text(pad_x + unit(6), (bar_y0 + bar_y1) / 2, text=f'{d_pct * 100:.1f}%',
                                       anchor='w', fill='white', font=('Segoe UI', 8, 'bold'), tags=(tag,))

        # Bottom compact legend
        ly = header_h + len(drives_info) * row_h + unit(4)
        lx = pad_x
        sw = unit(10)
        for fill_col, outline_col, text_key in (
            (ACCENT, '', 'chart.legend_scanned'),
            ('#c7bdd4', '', 'chart.legend_other'),
            ('#ede8f2', '#d5cbe0', 'chart.legend_free'),
        ):
            self.chart.create_rectangle(lx, ly + unit(2), lx + sw, ly + unit(2) + sw,
                                        fill=fill_col, outline=outline_col)
            lx += sw + unit(5)
            lbl = t(text_key)
            tid = self.chart.create_text(lx, ly, text=lbl, anchor='nw', fill=MUTED, font=(font, 8))
            bbox = self.chart.bbox(tid)
            lx = (bbox[2] if bbox else lx + unit(60)) + unit(14)

    def chart_tag_at_cursor(self):
        for tag in self.chart.gettags('current'):
            if tag in self.chart_paths or tag in self.chart_special_actions:
                return tag
        return None

    def _set_chart_hover(self, tag, hovered):
        if tag == 'chart_toggle':
            fill = '#dfd3ee' if hovered else PALE
            self.chart.itemconfigure('chart_toggle_box', fill=fill, outline=fill)
            return
        if tag.startswith('drive'):
            self.chart.itemconfigure(f'{tag}_bg', fill='#f4eff9' if hovered else PANEL)
            return
        if hovered:
            self.chart.itemconfigure(f'{tag}_box', outline='#30263b', width=2)
            self.chart.tag_raise(f'{tag}_box')
            self.chart.tag_raise(tag)
        else:
            self.chart.itemconfigure(f'{tag}_box', outline=self.chart_tile_colors.get(tag, ''), width=1)

    def chart_motion(self, event):
        tag = self.chart_tag_at_cursor()
        if tag != self.chart_hover_tag:
            if self.chart_hover_tag is not None:
                self._set_chart_hover(self.chart_hover_tag, False)
            self.chart_hover_tag = tag
            if tag is not None:
                self.chart.configure(cursor='hand2')
                self._set_chart_hover(tag, True)
            else:
                self.chart.configure(cursor='')
                self.hide_chart_tooltip()
        if tag and tag in self.chart_tooltips:
            self.show_chart_tooltip(event.x_root, event.y_root, self.chart_tooltips[tag])
        else:
            self.hide_chart_tooltip()

    def chart_leave(self, _):
        if self.chart_hover_tag is not None:
            self._set_chart_hover(self.chart_hover_tag, False)
            self.chart_hover_tag = None
        self.chart.configure(cursor='')
        self.hide_chart_tooltip()

    def show_chart_tooltip(self, x, y, text):
        if self.chart_tooltip_win is None or not self.chart_tooltip_win.winfo_exists():
            tip = tk.Toplevel(self.root)
            tip.overrideredirect(True)
            tip.attributes('-topmost', True)
            lbl = tk.Label(tip, text=text, bg='#302639', fg='white', font=(ui_font(), 8),
                           justify='left', padx=8, pady=5)
            lbl.pack()
            tip._label = lbl
            self.chart_tooltip_win = tip
        else:
            self.chart_tooltip_win._label.configure(text=text)
        charts.clamp_tooltip(self.chart_tooltip_win, x, y)

    def hide_chart_tooltip(self):
        if self.chart_tooltip_win is not None:
            try:
                self.chart_tooltip_win.destroy()
            except tk.TclError:
                pass
            self.chart_tooltip_win = None

    def chart_click(self, _):
        tag = self.chart_tag_at_cursor()
        if tag == 'chart_toggle':
            self.chart_expanded = not self.chart_expanded
            self.hide_chart_tooltip()
            self.draw_chart()
            return
        if tag in self.chart_special_actions:
            kind, target_folder = self.chart_special_actions[tag]
            if kind == 'direct_files':
                self.hide_chart_tooltip()
                self.show('all', folder=target_folder)
                return
        path = self.chart_paths.get(tag)
        if path is not None:
            self.hide_chart_tooltip()
            self.folder = path
            self.show('overview')
            return

    def chart_context_menu(self, event):
        tag = self.chart_tag_at_cursor()
        if tag in self.chart_special_actions:
            kind, path = self.chart_special_actions[tag]
            if kind != 'direct_files':
                return
        else:
            path = self.chart_paths.get(tag)
        if not path:
            return
        self.hide_chart_tooltip()
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label=t('btn.open_explorer'), command=lambda p=path: windows.reveal(p, directory=True))
        menu.add_command(label=t('btn.view_folder_files'), command=lambda p=path: self.show('all', folder=p))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def selection(self):
        return [self.rows[iid] for iid in self.table.selection() if iid in self.rows]

    def describe_selection(self):
        rows = self.selection()
        self.memory_button.pack_forget()
        files = rows and 'advice' in rows[0].keys()
        reveal = rows and 'path' in rows[0].keys() and self.mode != 'issues'
        eligible = files and all(row['advice'] in engine.RECYCLABLE for row in rows)
        self.reveal_button.state(['!disabled'] if reveal else ['disabled'])
        self.recycle_button.state(['!disabled'] if eligible and not self.job else ['disabled'])
        self.keep_button.state(['!disabled'] if len(rows) == 1 and 'keep' in rows[0].keys() and rows[0]['keep'] else ['disabled'])
        self.references_button.state(['!disabled'] if len(rows) == 1 and self.mode == 'models' else ['disabled'])
        if len(rows) == 1 and files:
            row = rows[0]
            advice_text = verdict.label(row['advice'])
            outline = f"{advice_text} · {row['what']}：{row['reason']}\n{row['path']}"
            if 'keep' in row.keys() and row['keep']:
                outline += t('detail.keep', path=row['keep'])
            system_file = row['name'].lower() if len(Path(row['path']).parts) == 2 else ''
            if system_file in ('pagefile.sys', 'hiberfil.sys'):
                try:
                    report = memory.read()
                    outline = f"{advice_text} · {row['what']}\n" + (
                        memory.describe(report, row['size']) if system_file == 'pagefile.sys'
                        else memory.describe_hibernate(report, row['size']))
                except OSError as error:
                    outline += t('detail.memory_error', error=error)
                if system_file == 'pagefile.sys' and not self.memory_button.winfo_manager():
                    self.memory_button.pack(side='left', padx=(6, 0))
            self.detail.set(outline)
        elif len(rows) == 1 and self.mode == 'issues':
            self.detail.set(f"{rows[0]['reason']}\n{rows[0]['path']}")
        elif len(rows) == 1 and self.mode == 'models':
            row = rows[0]
            newer = t('detail.newer_model', path=row['newer']) if row['newer'] else ''
            self.detail.set(f"{row['reason']}\n{row['path']}{newer}")
        elif len(rows) > 1 and files:
            self.detail.set(t('detail.multi_selected', count=len(rows), size=pretty(sum(row['size'] for row in rows))))
        else:
            self.detail.set('' if self.rows else self.empty_text)
        if self.mode == 'models':
            self.update_model_actions()

    @staticmethod
    def can_tick_model(row):
        return comfy.normalize_status(row['status']) == comfy.STATUS_UNUSED

    def model_tick_text(self, row):
        if not self.can_tick_model(row):
            return f'\u2003 {row["name"]}'
        mark = devpages.ON if row['path'] in self.model_checked else devpages.OFF
        return f'{mark} {row["name"]}'

    def ticked_models(self):
        if not self.model_checked:
            return []
        return [row for row in self.models_db.execute('SELECT * FROM models ORDER BY size DESC')
                if row['path'] in self.model_checked and self.can_tick_model(row)]

    def update_model_actions(self):
        rows = self.ticked_models()
        self.recycle_button.configure(text=t('comfy.clean.button', count=len(rows),
                                             size=pretty(sum(row['size'] for row in rows))))
        idle = not self.job
        self.recycle_button.state(['!disabled'] if rows and idle else ['disabled'])
        self.model_select_button.state(['!disabled'] if idle else ['disabled'])
        self.model_clear_button.state(['!disabled'] if rows and idle else ['disabled'])

    def refresh_model_ticks(self):
        for iid, row in self.rows.items():
            values = list(self.table.item(iid, 'values'))
            values[0] = self.model_tick_text(row)
            self.table.item(iid, values=values)
        self.update_model_actions()

    def click_model_tick(self, event):
        if (self.mode == 'models' and self.table.identify_region(event.x, event.y) == 'cell'
                and self.table.identify_column(event.x) == '#1'):
            self.toggle_model_tick(self.table.identify_row(event.y))

    def toggle_model_tick(self, iid):
        row = self.rows.get(iid)
        if self.mode != 'models' or self.job or row is None or not self.can_tick_model(row):
            return
        self.model_checked ^= {row['path']}
        self.refresh_model_ticks()

    def select_unused_models(self):
        """Tick every unused model the current search, filter and group show, on all pages."""
        if self.mode != 'models' or self.job:
            return
        _, statement, values = self.query()
        paths = [row['path'] for row in self.models_db.execute(statement, values) if self.can_tick_model(row)]
        self.model_checked.update(paths)
        self.refresh_model_ticks()
        if not paths:
            self.status.set(t('comfy.clean.none_unused'))

    def clear_model_ticks(self):
        self.model_checked.clear()
        self.refresh_model_ticks()

    def remove_ticked_models(self):
        rows = [dict(row) for row in self.ticked_models()]
        if self.job or self.closing or self.cleanup_active or not rows:
            return
        skipped = self.model_summary[3] if self.model_summary else 0
        total = pretty(sum(row['size'] for row in rows))
        warning = t('comfy.clean.warning')
        if skipped:
            warning += '\n' + t('comfy.clean.warning_skipped', count=skipped)
        lines = [f'{pretty(row["size"]):>12}   {row["path"]}' for row in rows]
        if devpages.confirm(self.root, lambda units: px(self.root, units), t('dialog.recycle_title'),
                            t('comfy.clean.heading', count=len(rows), size=total), lines, warning,
                            t('btn.confirm_move')):
            self.recycle_models(rows, skipped)

    def recycle_models(self, rows, accepted_issues):
        if self.job or self.closing or self.cleanup_active:
            return
        hwnd = int(self.root.wm_frame(), 0)
        model_roots, workflow_roots = list(self.model_roots), list(self.workflow_roots)
        cleanup_report = devpages.CleanupReport('comfy', [row['path'] for row in rows])

        def task():
            errors = []
            try:
                cleanup_report.begin_space(row['path'] for row in rows)
                removed, errors = comfyclean.recycle_unused(
                    rows, model_roots, workflow_roots, hwnd, self.cancel, accepted_issues, cleanup_report,
                    lambda current, count, path: self.report(current, count, 0, path))
                cleanup_report.finish_space()
                return removed, errors, cleanup_report
            finally:
                if not cleanup_report.save():
                    errors.append(t('cleanup.report_save_error'))

        self.model_cleanup = True
        self.cleanup_started = time.monotonic()
        self.cleanup_detail = t('comfy.clean.rechecking')
        self.launch('cleanup', t('comfy.clean.rechecking'), task)
        self.tick_scan()

    def finish_model_cleanup(self, removed, errors, cleanup):
        paths = {row['path'] for row in removed}
        self.model_checked -= paths
        if removed:
            gone = {os.path.normcase(path) for path in paths}
            self.forget_comfy_models(gone)
            self.forget_ai_models(gone)
        headline = t('status.cleanup_done', moved=len(removed), errors=len(errors))
        self.status.set(headline + '\n' + cleanup.space_summary())
        devpages.show_cleanup_report(
            self.root, lambda units: px(self.root, units), headline, cleanup,
            [f'{pretty(row["size"]):>12}   {row["name"]}' for row in removed], errors)
        self.page = 0

    def forget_comfy_models(self, paths):
        """Take removed files out of the ComfyUI audit. paths are normcased files or model folders."""
        ids = [(row['id'], row['path']) for row in self.models_db.execute(
            'SELECT id, path, status FROM models') if comfy.normalize_status(row['status']) != comfy.STATUS_MISSING
            and os.path.normcase(row['path']) in paths]
        if not ids:
            return
        with self.models_db:
            self.models_db.executemany('DELETE FROM models WHERE id=?', [(number,) for number, _ in ids])
        self.model_checked -= {path for _, path in ids}
        if self.model_summary:
            self.model_summary = (self.model_summary[0] - len(ids), *self.model_summary[1:])
            self.save_model_audit()

    def forget_ai_models(self, paths):
        """Take removed files out of the AI model list and its saved search."""
        page = self.pages.get('ai')
        if page is not None:
            page.forget(paths)
        when, data = devpages.load_cache('aimodels')
        models = aimodels.load_inventory(data)
        if models is not None:
            kept = [model for model in models if os.path.normcase(model.path) not in paths]
            if len(kept) != len(models):
                aimodels.mark_duplicates(kept)
                aipage.AiModels.save_inventory(kept, partial=devpages.cache_partial('aimodels'), when=when)

    def save_model_audit(self, when=None):
        record = self.index_directory / 'model-audit.json'
        try:
            if when is None:
                when = json.loads(record.read_text(encoding='utf-8'))['time']
        except (OSError, ValueError, KeyError, TypeError):
            when = time.time()
        try:
            record.write_text(json.dumps(
                {'time': when, 'summary': list(self.model_summary[:4]), 'models': self.model_roots,
                 'workflows': self.workflow_roots}, ensure_ascii=False), encoding='utf-8')
        except OSError:
            pass

    def open_selection(self):
        rows = self.selection()
        if rows and 'path' in rows[0].keys():
            try:
                windows.reveal(rows[0]['path'], self.mode == 'overview')
            except OSError as error:
                messagebox.showerror(t('dialog.cannot_open_path'), str(error), parent=self.root)

    def open_keep(self):
        rows = self.selection()
        if len(rows) == 1 and 'keep' in rows[0].keys() and rows[0]['keep']:
            try:
                windows.reveal(rows[0]['keep'])
            except OSError as error:
                messagebox.showerror(t('dialog.cannot_open_path'), str(error), parent=self.root)

    def activate_row(self, event):
        row = self.rows.get(self.table.identify_row(event.y))
        if row is None:
            return
        if self.mode == 'overview':
            self.folder = row['path']
            self.show('overview')
        elif self.mode == 'types':
            self.show('all', kind=row['kind'])
        elif self.mode == 'age':
            self.show('all', age=row['age'])
        elif 'advice' in row.keys() or self.mode == 'models':
            self.open_selection()

    def export(self):
        if (self.db is None and self.mode != 'models') or self.job:
            return
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension='.csv',
                                            filetypes=[(t('export.csv_type'), '*.csv')], initialfile='disk-inspector.csv')
        if not path:
            return
        columns, sql, values = self.query()
        columns = [(key, label, width) for key, label, width in columns if key != 'share']
        keys = [key for key, _, _ in columns]
        disk_path = self.models_database if self.mode == 'models' else self.database
        extras = ['path', 'reason'] if 'advice' in keys else []
        if self.mode == 'models':
            extras = ['workflows', 'newer', 'reason']
        elif self.mode == 'plan':
            extras.append('keep')
        labels = {'path': t('export.col_path'), 'reason': t('export.col_reason'), 'workflows': t('export.col_workflows'),
                  'newer': t('export.col_newer'), 'keep': t('export.col_keep')}

        def task():
            connection = engine.connect(disk_path)
            pending = None
            try:
                with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8-sig', newline='', suffix='.tmp',
                                                 dir=Path(path).parent, delete=False) as file:
                    pending = Path(file.name)
                    writer = csv.writer(file)
                    writer.writerow([label + (t('export.bytes_suffix') if key in ('size', 'reclaim', 'delta', 'previous', 'estimate') else '') for key, label, _ in columns]
                                    + [labels[key] for key in extras])
                    count = 0
                    for row in connection.execute(sql, values):
                        if self.cancel.is_set():
                            raise engine.Cancelled
                        fields = keys + extras
                        writer.writerow([self.formatted(key, row[key], True) for key in fields])
                        count += 1
                if self.cancel.is_set():
                    raise engine.Cancelled
                os.replace(pending, path)
                return count, path
            finally:
                connection.close()
                if pending is not None:
                    pending.unlink(missing_ok=True)

        self.launch('export', t('export.status'), task)

    def save_baseline(self):
        if self.job or self.db is None:
            return
        if self.partial:
            messagebox.showinfo(t('dialog.scan_incomplete_title'), t('dialog.scan_incomplete_save'), parent=self.root)
            return
        destination = filedialog.asksaveasfilename(parent=self.root, defaultextension='.diskscan',
                                                  filetypes=[(t('dialog.baseline_filetype'), '*.diskscan')],
                                                  initialfile=f'disk-baseline-{date(self.scan_date)}.diskscan')
        if not destination:
            return

        def task():
            connection = engine.connect(self.database)
            fd, name = tempfile.mkstemp(suffix='.tmp', dir=Path(destination).parent)
            os.close(fd)
            try:
                engine.save_baseline(connection, name, self.cancel, self.scan_date)
                if self.cancel.is_set():
                    raise engine.Cancelled
                os.replace(name, destination)
                return destination
            finally:
                connection.close()
                Path(name).unlink(missing_ok=True)

        self.launch('save', t('status.saving_baseline'), task)

    def schedule_db_upgrade(self, db_path):
        if not db_path:
            return
        db_copy = Path(db_path)

        def work():
            with self.upgrade_lock:
                try:
                    updated = engine.upgrade_game_classification(
                        db_copy, cancel=lambda: self.closing or self.database != db_copy
                    )
                except (OSError, sqlite3.Error):
                    return
            if updated and not self.closing and self.database == db_copy:
                self.events.put(('db_upgraded', db_copy))

        threading.Thread(target=work, daemon=True).start()

    def schedule_auto_baseline(self, db_path, scan_date):
        if not db_path or not scan_date:
            return
        db_copy = Path(db_path)

        def work():
            with self.baseline_lock:
                try:
                    saved = engine.auto_save_baseline(db_copy, self.index_directory, scan_date)
                except (OSError, sqlite3.Error, engine.Cancelled):
                    return
            if saved is not None:
                self.events.put(('auto_baseline_saved', str(saved)))

        threading.Thread(target=work, daemon=True).start()

    def current_scan_roots(self):
        if self.db is None:
            return []
        try:
            return engine.scan_roots(self.db)
        except sqlite3.Error:
            return []

    @staticmethod
    def growth_baseline_label(captured_ns, is_latest):
        when = datetime.fromtimestamp(captured_ns / 1e9).strftime('%Y-%m-%d %H:%M')
        return when + (t('growth.latest_tag') if is_latest else '')

    def refresh_growth_baselines(self):
        roots = self.current_scan_roots()
        self.growth_baselines = engine.list_baselines(self.index_directory, roots, exclude_date=self.scan_date)
        if self.growth_combo is None:
            return
        if not self.growth_baselines:
            self.growth_combo['values'] = [t('growth.no_baselines')]
            self.growth_choice.set(t('growth.no_baselines'))
            self.growth_combo.state(['disabled'])
            return
        self.growth_combo.state(['!disabled'])
        labels = [self.growth_baseline_label(ts, idx == 0) for idx, (ts, _) in enumerate(self.growth_baselines)]
        self.growth_combo['values'] = labels
        selected_idx = 0
        if self.growth_selected_path is not None:
            for idx, (_, path) in enumerate(self.growth_baselines):
                if path == self.growth_selected_path:
                    selected_idx = idx
                    break
        self.growth_choice.set(labels[selected_idx])

    def select_growth_baseline(self):
        if not self.growth_baselines or self.job or self.db is None:
            return
        chosen_label = self.growth_choice.get()
        for idx, (ts, path) in enumerate(self.growth_baselines):
            if self.growth_baseline_label(ts, idx == 0) == chosen_label:
                self.compare_baseline_file(path)
                return

    def auto_compare_growth(self):
        if (self.mode != 'growth' or self.job or self.db is None or self.partial
                or self.baseline_info is not None):
            return
        self.refresh_growth_baselines()
        if self.growth_baselines:
            self.compare_baseline_file(self.growth_baselines[0][1])

    def compare_baseline_file(self, source):
        if self.job or self.db is None or not source:
            return
        if self.partial:
            messagebox.showinfo(t('dialog.scan_incomplete_title'), t('dialog.scan_incomplete_load'), parent=self.root)
            return
        self.growth_selected_path = Path(source)

        def task():
            connection = engine.connect(self.database)
            try:
                return engine.compare_baseline(connection, source, self.cancel)
            finally:
                connection.close()

        self.launch('growth', t('status.loading_baseline'), task)

    def load_baseline(self):
        if self.job or self.db is None:
            return
        if self.partial:
            messagebox.showinfo(t('dialog.scan_incomplete_title'), t('dialog.scan_incomplete_load'), parent=self.root)
            return
        source = filedialog.askopenfilename(parent=self.root, filetypes=[(t('dialog.baseline_filetype'), '*.diskscan')])
        if not source:
            return
        self.compare_baseline_file(source)

    def make_plan(self):
        if self.job or self.db is None:
            return
        volume = self.plan_volume.get()
        target = self.minimum(variable=self.target)
        if not volume or target is None:
            return

        def task():
            connection = engine.connect(self.database)
            try:
                return engine.cleanup_plan(connection, volume, target, self.cancel, windows.on_disk, self.report)
            finally:
                connection.close()

        self.launch('plan', t('status.making_plan', volume=volume), task)

    def model_scope(self):
        if self.job:
            return
        dialog = tk.Toplevel(self.root)
        dialog.title(t('dialog.model_scope_title'))
        dialog.transient(self.root)
        width, height = fit_window(dialog, 760, 480)
        dialog.geometry(f'{width}x{height}')
        panel = ttk.Frame(dialog, padding=16)
        panel.pack(fill='both', expand=True)
        models, workflows = self.model_roots.copy(), self.workflow_roots.copy()

        def area(title, subtitle, paths):
            ttk.Label(panel, text=title, font=(ui_font(), 12, 'bold')).pack(anchor='w', pady=(8, 0))
            ttk.Label(panel, text=subtitle, wraplength=width - px(dialog, 48)).pack(anchor='w')
            row = ttk.Frame(panel)
            row.pack(fill='both', expand=True, pady=(5, 4))
            items = tk.Listbox(row, height=4, font=(ui_font(), BODY), exportselection=False, bg=PANEL, fg=INK)
            items.pack(side='left', fill='both', expand=True)
            controls = ttk.Frame(row)
            controls.pack(side='left', padx=(6, 0))

            def redraw():
                items.delete(0, 'end')
                items.insert('end', *paths)

            def add():
                directory = filedialog.askdirectory(parent=dialog, initialdir=paths[-1] if paths else Path.home())
                if directory:
                    path = Path(directory)
                    if paths is models and (path / 'models').is_dir():
                        path /= 'models'
                    if engine.normal(path) not in {engine.normal(old) for old in paths}:
                        paths.append(str(path))
                        redraw()

            def remove():
                for index in reversed(items.curselection()):
                    del paths[index]
                redraw()

            button(controls, t('dialog.add_folder'), add).pack(fill='x', pady=(0, 4))
            button(controls, t('dialog.remove_selected'), remove).pack(fill='x')
            redraw()
            return redraw

        footer = ttk.Frame(panel)
        footer.pack(side='bottom', fill='x', pady=(10, 0))
        redraw_models = area(t('dialog.model_folders_title'), t('dialog.model_folders_sub'), models)
        redraw_workflows = area(t('dialog.workflow_folders_title'), t('dialog.workflow_folders_sub'), workflows)

        def run():
            if not models or not workflows:
                messagebox.showinfo(t('dialog.missing_scope_title'), t('dialog.missing_scope_msg'), parent=dialog)
                return
            dialog.destroy()
            self.start_model_audit(models, workflows)

        def discover():
            found_models, found_workflows = comfy.discover([path for path, fixed in self.drive_list if fixed])
            for additions, current in ((found_models, models), (found_workflows, workflows)):
                existing = {engine.normal(path) for path in current}
                current.extend(path for path in additions if engine.normal(path) not in existing)
            redraw_models()
            redraw_workflows()
            if not found_models and not found_workflows:
                messagebox.showinfo(t('dialog.not_found_title'), t('dialog.not_found_msg'), parent=dialog)

        button(footer, t('dialog.compare_refs'), run, True).pack(side='right')
        button(footer, t('btn.cancel'), dialog.destroy).pack(side='right', padx=8)
        button(footer, t('dialog.detect_comfy'), discover).pack(side='left', padx=(0, 6))
        if self.model_summary and self.model_summary[4]:
            button(footer, t('dialog.last_skipped'), lambda: self.text_dialog(
                t('dialog.workflow_skipped_title'), '\n\n'.join(f'{path}\n{reason}' for path, reason in self.model_summary[4]), dialog)).pack(side='left')
        dialog.bind('<Escape>', lambda _: dialog.destroy())
        dialog.grab_set()

    def start_model_audit(self, models, workflows):
        if self.job:
            return
        self.model_roots, self.workflow_roots = models, workflows
        self.model_checked.clear()
        self.model_filter.set(t('filter.models_all'))
        self.show('models')

        def task():
            connection = engine.connect(self.models_database)
            try:
                return comfy.audit(connection, models, workflows, self.cancel)
            finally:
                connection.close()

        self.launch('models', t('status.auditing_models'), task)

    def show_references(self):
        selection = self.selection()
        if len(selection) == 1 and self.mode == 'models':
            row = selection[0]
            references = row['workflows'] or t('detail.no_model_refs')
            self.text_dialog(row['name'], references, self.root)

    @staticmethod
    def text_dialog(title, contents, parent):
        dialog = tk.Toplevel(parent)
        dialog.title(title)
        width, height = fit_window(dialog, 720, 375)
        dialog.geometry(f'{width}x{height}')
        dialog.minsize(*fit_window(dialog, 480, 240))
        dialog.transient(parent)
        panel = ttk.Frame(dialog, padding=12)
        panel.pack(fill='both', expand=True)
        previous_grab = parent.grab_current()

        def close():
            dialog.destroy()
            if previous_grab is not None:
                previous_grab.grab_set()

        button(panel, t('btn.close'), close).pack(side='bottom', anchor='e', pady=(8, 0))
        box = ttk.Frame(panel)
        box.pack(fill='both', expand=True)
        text = tk.Text(box, height=1, bg=PANEL, fg=INK, wrap='word', font=(ui_font(), BODY))
        vertical = ttk.Scrollbar(box, orient='vertical', command=text.yview)
        text.configure(yscrollcommand=vertical.set)
        vertical.pack(side='right', fill='y')
        text.pack(side='left', fill='both', expand=True)
        text.insert('1.0', contents)
        text.configure(state='disabled')
        if previous_grab is not None:
            dialog.grab_set()
        dialog.bind('<Escape>', lambda _: close())
        dialog.protocol('WM_DELETE_WINDOW', close)

    def preview(self):
        rows = self.selection()
        if self.job or not rows or any(row['advice'] not in engine.RECYCLABLE for row in rows):
            return
        dialog = tk.Toplevel(self.root)
        dialog.title(t('dialog.recycle_title'))
        dialog.transient(self.root)
        width, height = fit_window(dialog, 770, 420)
        dialog.geometry(f'{width}x{height}')
        dialog.minsize(*fit_window(dialog, 600, 300))
        panel = ttk.Frame(dialog, padding=16)
        panel.pack(fill='both', expand=True)
        estimate = t('cleanup.estimated_size', size=pretty(sum(row['size'] for row in rows)))
        ttk.Label(panel, font=(ui_font(), 13, 'bold'),
                  text=t('dialog.recycle_heading', count=len(rows), size=estimate)).pack(anchor='w')
        ttk.Label(panel, text=t('dialog.recycle_warning'), wraplength=width - px(dialog, 48)).pack(anchor='w', pady=(5, 10))
        ttk.Label(panel, text=t('cleanup.to_recycle')).pack(anchor='w')
        footer = ttk.Frame(panel)
        footer.pack(side='bottom', fill='x', pady=(10, 0))

        def proceed():
            dialog.destroy()
            self.cleanup(rows)

        button(footer, t('btn.confirm_move'), proceed, True).pack(side='right')
        cancel = button(footer, t('btn.cancel'), dialog.destroy)
        cancel.pack(side='right', padx=8)
        cancel.focus_set()
        listing = ttk.Frame(panel)
        listing.pack(fill='both', expand=True)
        text = tk.Text(listing, height=1, wrap='word', font=(ui_font(), BODY), bg=PANEL, fg=INK, padx=8, pady=8)
        scrollbar = ttk.Scrollbar(listing, orient='vertical', command=text.yview)
        text.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right', fill='y')
        text.pack(fill='both', expand=True)
        for row in rows:
            text.insert('end', f"{row['path']}\n{pretty(row['size'])} · {row['reason']}\n\n")
        text.configure(state='disabled')
        dialog.bind('<Escape>', lambda _: dialog.destroy())
        dialog.grab_set()

    def cleanup(self, rows):
        if self.job or self.cleanup_active or self.closing or self.db is None:
            return
        selected_ids = {row['id'] for row in rows}
        hwnd = int(self.root.wm_frame(), 0)
        disk_path = self.database
        cleanup_report = devpages.CleanupReport('files', [row['path'] for row in rows])

        def task():
            connection = engine.connect(disk_path)
            policy = engine.Policy()
            survivors = {}
            removed = []
            errors = []
            try:
                cleanup_report.begin_space(row['path'] for row in rows)
                for index, row in enumerate(rows):
                    if self.cancel.is_set():
                        errors.extend(t('dialog.stopped_suffix', path=entry['path']) for entry in rows[index:])
                        break
                    path = row['path']
                    cleanup_report.start(index)
                    self.report(index + 1, len(rows), 0, path)
                    try:
                        meta = engine.checked_file(row)
                        if meta.st_nlink != 1 or policy.classify(path, meta)[1] not in engine.RECYCLABLE:
                            raise OSError(t('dialog.err_not_recyclable'))
                        match = connection.execute('SELECT digest FROM duplicates WHERE id=?', (row['id'],)).fetchone()
                        if match:
                            digest = match['digest']
                            if digest not in survivors:
                                copies = connection.execute('SELECT f.* FROM files f JOIN duplicates d ON d.id=f.id WHERE d.digest=?', (digest,))
                                for copy in copies:
                                    if copy['id'] in selected_ids:
                                        continue
                                    try:
                                        if engine.fingerprint(copy, self.cancel, True)[0] == digest:
                                            survivors[digest] = copy
                                            break
                                    except OSError:
                                        continue
                            if digest not in survivors:
                                raise OSError(t('dialog.err_keep_one_copy'))
                            engine.checked_file(survivors[digest])
                        latest = engine.checked_file(row)
                        if latest.st_nlink != 1 or (latest.st_dev, latest.st_ino) != (meta.st_dev, meta.st_ino):
                            raise OSError(t('dialog.err_replaced'))
                        if self.cancel.is_set():
                            raise engine.Cancelled
                        windows.recycle(path, hwnd)
                        removed.append(row)
                        cleanup_report.finish(index, row['size'], ())
                    except OSError as error:
                        detail = f'{path}\n{error}'
                        errors.append(detail)
                        cleanup_report.finish(index, 0, (detail,))
                    except engine.Cancelled:
                        errors.extend(t('dialog.stopped_suffix', path=entry['path']) for entry in rows[index:])
                        break
                if removed:
                    try:
                        Path(str(self.database) + '.seal').unlink(missing_ok=True)
                    except OSError:
                        pass
                    with connection:
                        if engine.is_normalized(connection):
                            for row in removed:
                                connection.execute('DELETE FROM files_raw WHERE id=?', (row['id'],))
                                connection.execute('''
                                    WITH RECURSIVE ancestors(id) AS (
                                        SELECT id FROM folders_raw WHERE path=?
                                        UNION ALL
                                        SELECT f.parent_id FROM folders_raw f
                                        JOIN ancestors a ON f.id=a.id WHERE f.parent_id IS NOT NULL
                                    ) UPDATE folders_raw SET size=size-?, count=count-1
                                      WHERE id IN (SELECT id FROM ancestors)
                                ''', (row['folder'], row['size']))
                        else:
                            for row in removed:
                                connection.execute('DELETE FROM files WHERE id=?', (row['id'],))
                                connection.execute('''
                                    WITH RECURSIVE ancestors(path) AS (
                                        SELECT ? UNION ALL SELECT f.parent FROM folders f
                                        JOIN ancestors a ON f.path=a.path WHERE f.parent IS NOT NULL
                                    ) UPDATE folders SET size=size-?, count=count-1
                                      WHERE path IN (SELECT path FROM ancestors)
                                ''', (row['folder'], row['size']))
                        connection.execute('DELETE FROM duplicates')
                        connection.execute('DELETE FROM plan')
                        connection.execute('DELETE FROM growth')
                cleanup_report.finish_space()
                return len(removed), sum(row['size'] for row in removed), errors, cleanup_report
            finally:
                connection.close()
                if not cleanup_report.save():
                    errors.append(t('cleanup.report_save_error'))

        self.cleanup_started = time.monotonic()
        self.cleanup_detail = t('status.rechecking_files')
        self.launch('cleanup', t('status.rechecking_files'), task)
        self.tick_scan()


def remove_database(path):
    for suffix in ('', '.seal', '-wal', '-shm', '-journal'):
        try:
            Path(str(path) + suffix).unlink(missing_ok=True)
        except OSError:
            return


def _scan_db_targets(directory):
    base = Path(directory)
    scan_targets = []
    if base.is_dir():
        for pattern in ('scan-*.sqlite*', 'mft-*.sqlite*', 'preview-*.sqlite*'):
            scan_targets.extend(p for p in base.glob(pattern) if p.is_file())
        last_scan = base / 'last-scan.json'
        if last_scan.is_file():
            scan_targets.append(last_scan)
    baseline_targets = []
    bdir = base / 'baselines'
    if bdir.is_dir():
        baseline_targets.extend(p for p in bdir.glob('*.sqlite*') if p.is_file())
    return scan_targets, baseline_targets


def scan_storage_stats(directory):
    scan_targets, baseline_targets = _scan_db_targets(directory)

    def _sum(paths):
        total = 0
        for p in paths:
            try:
                total += p.stat().st_size
            except OSError:
                pass
        return total

    scan_bytes = _sum(scan_targets)
    baseline_bytes = _sum(baseline_targets)
    return {
        'scan_bytes': scan_bytes,
        'scan_files': len(scan_targets),
        'baseline_bytes': baseline_bytes,
        'baseline_files': len(baseline_targets),
        'total_bytes': scan_bytes + baseline_bytes,
        'total_files': len(scan_targets) + len(baseline_targets),
    }


def purge_scan_databases(directory):
    scan_targets, baseline_targets = _scan_db_targets(directory)
    deleted = 0
    freed = 0
    for path in [*scan_targets, *baseline_targets]:
        try:
            sz = path.stat().st_size
        except OSError:
            sz = 0
        try:
            path.unlink(missing_ok=True)
            deleted += 1
            freed += sz
        except OSError:
            pass
    return deleted, freed


def read_scan_metadata(directory):
    try:
        meta = json.loads((directory / 'last-scan.json').read_text(encoding='utf-8'))
        if (re.fullmatch(r'scan-[a-zA-Z0-9_-]+\.sqlite', meta['database'])
                and all(type(meta[key]) is int for key in ('count', 'total', 'skipped', 'date'))):
            return meta
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def write_scan_metadata(directory, meta):
    pending = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory, delete=False) as stream:
            pending = Path(stream.name)
            json.dump(meta, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, directory / 'last-scan.json')
    finally:
        if pending is not None:
            try:
                pending.unlink(missing_ok=True)
            except OSError:
                pass


def _parse_startup_args(argv):
    start_page, start_scope = 'dashboard', None
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == '--page' and idx + 1 < len(argv):
            start_page = argv[idx + 1]
            idx += 2
        elif arg == '--scope' and idx + 1 < len(argv):
            start_scope = argv[idx + 1]
            idx += 2
        else:
            idx += 1
    return start_page, start_scope


def main():
    if sys.platform != 'win32':
        raise SystemExit(t('app.win_only'))
    if sys.argv[1:] == ['--smoke-test']:
        assert engine.fingerprint_algorithm() == 'blake3'
        exe = native_scanner.find_binary()
        if exe is not None:
            assert subprocess.run([str(exe), '--version'], capture_output=True, check=True,
                                  creationflags=cleaners.NO_WINDOW).returncode == 0
        for code in i18n.SUPPORTED_CODES:
            with i18n.resource_path('locales', f'{code}.json').open(encoding='utf-8') as stream:
                assert json.load(stream)
        assert i18n.resource_path('assets', 'disk-inspector.png').is_file()
        root = tk.Tk()
        root.withdraw()
        root.destroy()
        return
    start_page, start_scope = _parse_startup_args(sys.argv[1:])
    windows.enable_dpi_awareness()
    root = tk.Tk()
    root.tk.call('tk', 'scaling', windows.system_dpi() / 72)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    launch_with_splash(root, DATA_DIR, start_page=start_page, start_scope=start_scope)
    root.mainloop()


if __name__ == '__main__':
    main()
